"""AWS sidebar panel — the resource types in ``core.aws_resources``, via the ``aws`` CLI.

Same shape as the Kubernetes panel: profile/region selectors on top, a
resource tree, a details pane underneath, and everything that shells
out runs through the thread bridge so the window never freezes. No
auto-refresh timer — every call is a real API request that costs
latency (and sometimes money), so refreshes are on demand.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock

from PyQt6.QtCore import QSettings, Qt, QTimer
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QComboBox,
    QDialog,
    QPushButton,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QSizePolicy,
    QSplitter,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core import aws_advisor, aws_cli, aws_redact
from polyglot_ai.core.aws_connection import (
    AwsConnectionContext,
    CallerChecks,
    IdentityAttempt,
    Issue,
    diagnose,
    next_request_order,
    valid_identity,
)
from polyglot_ai.core.aws_resources import (
    BY_KEY,
    RESOURCE_TYPES,
    default_snapshot_name,
    ecr_login_command,
    format_summary,
    list_snapshots_command,
    snapshot_command,
    snapshot_name_problem,
    sort_rows,
)
from polyglot_ai.ui import theme
from polyglot_ai.ui import theme_colors as tc
from polyglot_ai.ui.panels import shared_icons
from polyglot_ai.ui.panels.aws_advisor import AdvisorDialog, LocalFilter
from polyglot_ai.ui.panels.aws_recovery import AwsRecovery, IdentityWait
from polyglot_ai.ui.panels.aws_session import AwsSessions, AwsSetupWindow
from polyglot_ai.ui.panels.aws_setup import CONSOLE, ProfileDialog, SetupMethod, setup_arguments
from polyglot_ai.ui.thread_bridge import call_on_gui, run_in_thread
from polyglot_ai.ui.widgets.icon_button import make_icon_button

logger = logging.getLogger(__name__)

#: ``us-east-1``, ``ap-southeast-2``, ``us-gov-west-1``… Checked before a
#: typed region is used: a typo would otherwise cost a dozen failing calls.
_REGION_RE = re.compile(r"[a-z]{2}(-[a-z]+)+-\d+")

#: Added to the details title when a refresh no longer lists the resource.
_GONE_SUFFIX = " · no longer listed"


def _pretty(output: str) -> str:
    """Pretty-print JSON output; pass anything else through."""
    try:
        return json.dumps(json.loads(output), indent=2)
    except (json.JSONDecodeError, TypeError):
        return output


_GROUPS = {
    "Compute": ("ec2", "lambda", "ecs", "eks", "ecr"),
    "Databases": ("rds", "dynamodb"),
    "Storage": ("s3",),
    "Networking": ("vpc", "subnets", "elb", "target_groups", "security_groups"),
    "Messaging": ("sqs", "sns"),
    "Operations": ("alarms", "cloudformation"),
}


class _DispatchBlocked(Exception):
    """A prepared command no longer has a valid target or confirmation."""


class _Superseded(_DispatchBlocked):
    """Another check invalidated this operation and owns any recovery UI."""


class _PolicyChanged(_DispatchBlocked):
    """The user must reconfirm. This does not signal an authentication error."""


def _safe_failure(exc: Exception) -> str:
    if isinstance(exc, _Superseded):
        return str(exc)
    if isinstance(exc, OSError):
        return "The response could not be written or read locally."
    return aws_cli.explain_error(str(exc))


class _PanelWork:
    """Cancellation shared by workers, including during Qt's shutdown event passes."""

    def __init__(self):
        self.processes = aws_cli.CliProcesses()
        self.stopped = self.processes.stopped
        self.overview = aws_cli.CliProcesses()

    def replace_overview(self) -> None:
        self.overview.stop()
        self.overview = aws_cli.CliProcesses()

    def stop(self) -> None:
        self.processes.stop()
        self.overview.stop()


class _Listing:
    """What the listings found, and the ``call`` each fetcher makes them with."""

    def __init__(
        self,
        profile: str,
        region: str,
        runtime: aws_cli.CliRuntime | None = None,
        *,
        processes: aws_cli.CliProcesses | None = None,
        owner: AwsConnectionContext | None = None,
    ) -> None:
        self.processes = processes
        self.cancelled = processes.stopped if processes else Event()
        self.requested_at = next_request_order()
        self.checked_at: int | None = None
        self.failure_at: int | None = None
        self.owner = owner
        self.initial_at: int | None = None
        self.discovery: AwsConnectionContext | None = None
        self.attempt: IdentityAttempt | None = None
        self.runtime = runtime

        self.profile, self.region = profile, region
        self.result: dict = {"identity": None, "errors": {}, "notes": {}, "tokens": {}}
        self.lock = Lock()
        self.auth_error = ""

    def _reject(self, context: AwsConnectionContext, started: int, error: str) -> None:
        """Publish a rejection immediately, even when Qt is busy with another view."""
        if not context.authenticated or self.cancelled.is_set():
            return
        context.checks.reject(started)
        with self.lock:
            if self.failure_at is None or started >= self.failure_at:
                self.failure_at = started
                self.auth_error = error

    def service(self, argv, *, before_launch, **kwargs):
        """Use the actual service request's start order, including parallel detail calls."""
        started = next_request_order()

        def prepare():
            nonlocal started
            before_launch()
            started = next_request_order()

        output, code = aws_cli.run(argv, before_launch=prepare, **kwargs)
        if code and self.owner and diagnose(output).authentication_failed:
            self._reject(self.owner, started, output)
        return output, code

    def __call__(self, argv, **kwargs):
        """A caller-verified read for the details pane."""
        self.check_dispatch()
        return self.service(
            argv, before_launch=self.check_dispatch, processes=self.processes, **kwargs
        )

    def identity(self, context: AwsConnectionContext | None = None) -> dict | None:
        identity = self.caller("identity")(["sts", "get-caller-identity"])
        if not valid_identity(identity):
            error = self.result["errors"].setdefault("identity", "Invalid AWS caller identity")
            issue = diagnose(error)
            if (
                context
                and self.checked_at is not None
                and (issue.authentication_failed or issue.kind == "malformed")
            ):
                self._reject(context, self.checked_at, error)
            return None
        return identity

    def begin_discovery(self) -> dict | None:
        """Order the first refresh check against reads already in progress."""
        previous = self.owner
        identity = self.identity(previous)
        self.initial_at = self.checked_at
        if not identity:
            return None
        assert self.initial_at is not None
        if previous and previous.matches(identity):
            previous.checks.confirmed(self.initial_at)
            if not previous.can_dispatch(self.initial_at):
                return None
            self.discovery = previous
        else:
            if previous and previous.authenticated:
                previous.checks.reject(self.initial_at)
                if previous.checks.superseded(self.initial_at):
                    return None
            # The worker may verify another batch before the GUI switches
            # callers. The new caller gets its own evidence from the start.
            self.discovery = AwsConnectionContext(self.profile, self.region).verified(
                identity, production=False, checked_at=self.initial_at
            )
        self.owner = self.discovery
        return identity

    def verify(self, context: AwsConnectionContext) -> str:
        """Empty string on a fresh match. Never authorize from a previous STS result."""
        if not context.authenticated:
            return "AWS identity changed"
        identity = self.identity(context)
        if not identity:
            return self.result["errors"]["identity"]
        assert self.checked_at is not None
        if self.initial_at is None:
            self.initial_at = self.checked_at
        if not context.matches(identity):
            self._reject(context, self.checked_at, "AWS identity changed")
            return "AWS identity changed"
        context.checks.confirmed(self.checked_at, since=self.initial_at)
        return ""

    def check_dispatch(self, *, confirmed: bool = False) -> None:
        since = self.requested_at if confirmed else self.initial_at
        if self.owner and not self.owner.can_dispatch(since):
            raise _Superseded("Caller check superseded. Please retry.")

    def caller(self, section: str, token: str = ""):
        """``call(argv)`` for one section's fetcher.

        ``token`` continues a listing that an earlier call cut short: it
        goes on the fetcher's ``--max-items`` call, the one that left it.
        """
        result, lock = self.result, self.lock

        def note(text: str) -> None:
            with lock:
                result["notes"].setdefault(section, text)

        def fail(text: str) -> None:
            with lock:
                result["errors"].setdefault(section, text)

        def check_active():
            if self.cancelled.is_set() or (self.owner and not self.owner.authenticated):
                raise _DispatchBlocked("AWS request cancelled")
            if section != "identity":
                self.check_dispatch()
                if self.auth_error:
                    raise _DispatchBlocked("AWS authentication failed")

        def before_launch():
            check_active()
            if section == "identity":
                self.checked_at = next_request_order()

        def call(argv: list[str], *, global_call: bool = False, report=fail):
            capped = "--max-items" in argv
            if capped and token:
                argv = [*argv, "--starting-token", token]
            attempt = self.attempt if section == "identity" and self.initial_at is None else None
            # Only discovery calls get bounded retries. Never replay a user action.
            for delay in (0, 0.4, 1.2):
                try:
                    if delay:
                        check_active()
                        if self.processes:
                            self.cancelled.wait(delay)
                        else:
                            time.sleep(delay)
                    before_launch()
                    execute = aws_cli.run if section == "identity" else self.service
                    if attempt:
                        attempt.stage = "running"
                    out, code = execute(
                        argv,
                        profile=self.profile,
                        region="" if global_call else self.region,
                        before_launch=before_launch,
                        processes=self.processes,
                        **({"runtime": self.runtime} if self.runtime else {}),
                    )
                    check_active()
                except _DispatchBlocked:
                    return None
                if not code:
                    break
                issue = diagnose(out)
                if attempt and (issue.kind == "timeout" or code == 124):
                    # The panel owns the single retry for initial timeouts.
                    # Never stack it on top of the discovery retry loop.
                    attempt.stage = "timeout"
                    break
                if not issue.transient or aws_cli.classify(argv) != "read":
                    break
            if attempt and attempt.stage != "timeout":
                attempt.stage = "returned"
            if code != 0:
                report(out.removeprefix("Error: "))
                return None
            try:
                data = json.loads(out) if out else {}
            except json.JSONDecodeError:
                report("Unexpected (non-JSON) output")
                return None
            # ``--max-items N`` stops the listing at N and leaves a
            # NextToken; without a note the section would look complete.
            if isinstance(data, dict) and data.get("NextToken") and capped:
                limit = argv[argv.index("--max-items") + 1]
                note(f"Only the first {limit} are shown — there are more.")
                with lock:
                    result["tokens"].setdefault(section, str(data["NextToken"]))
            return data

        # Fetchers with their own caps (ECS) report them the same way.
        call.note = note
        # For the per-row lookups that only fill in Status/Info: the
        # listing itself worked, so their failures aren't worth a line.
        call.quiet = lambda argv, **kw: call(argv, report=lambda text: None, **kw)
        return call

    def part(self, key: str, rows: list[dict]) -> dict:
        """One section as it stands: what the panel is told when it arrives."""
        with self.lock:
            return {
                "rows": rows,
                "error": self.result["errors"].get(key, ""),
                "note": self.result["notes"].get(key, ""),
                "token": self.result["tokens"].get(key, ""),
            }


class _ConfirmedCommand:
    """Bind one confirmed action to the displayed account and production policy."""

    def __init__(self, context: AwsConnectionContext, prefs: QSettings, listing: _Listing):
        self.listing = listing
        self.context = context
        # A second window may change this setting. Capture the store location
        # on the GUI thread, and use a separate QSettings instance in the worker.
        self.settings_args = (
            (prefs.format(), prefs.scope(), prefs.organizationName(), prefs.applicationName())
            if prefs.organizationName()
            else (prefs.fileName(), prefs.format())
        )

    def check_policy(self) -> None:
        settings = QSettings(*self.settings_args)
        settings.sync()
        marked = settings.value(f"aws/production/{self.context.account}", False, type=bool)
        if settings.status() != QSettings.Status.NoError:
            raise _PolicyChanged(
                "Cannot verify production settings. Check settings and confirm again."
            )
        self.listing.check_dispatch(confirmed=True)
        if not self.context.permits_action(marked):
            raise _PolicyChanged(
                "Production setting changed. Review the account and confirm again."
            )

    def __call__(self, argv, **kwargs):
        # The payload and other files have been prepared. Recheck the caller
        # here and guard consent again immediately before process creation.
        error = self.listing.verify(self.context)
        if error:
            raise _DispatchBlocked(error)
        self.check_policy()
        return self.listing.service(argv, before_launch=self.check_policy, **kwargs)


def fetch_overview(
    profile: str, region: str, on_part=None, *, listing: _Listing | None = None
) -> dict:
    """Identity, then every resource type in ``RESOURCE_TYPES``. Runs off-thread.

    Each section fails independently (one missing permission must not
    blank the panel); errors come back per section. The lists run in
    parallel — each is a separate CLI process that takes about a second.

    Report the initial identity and then completed services in small batches.
    Keep each batch private until a subsequent STS call confirms its caller.
    """
    from concurrent.futures import ThreadPoolExecutor, wait

    listing = listing or _Listing(profile, region)
    result = listing.result
    for rt in RESOURCE_TYPES:
        result[rt.key] = []

    ident = listing.begin_discovery()
    if not ident:
        # Without an identity nothing else will work — don't make a dozen
        # more calls that produce the same credentials error.
        return result
    context = listing.discovery
    assert context is not None
    result["identity"] = ident
    if on_part is not None:
        on_part("identity", ident)

    def run_type(rt):
        try:
            return rt.key, rt.fetch(listing.caller(rt.key))
        except Exception:  # a parser surprise must not sink the rest
            logger.warning("AWS %s listing failed", rt.key)
            with listing.lock:
                result["errors"].setdefault(rt.key, "Couldn't read the AWS listing.")
            return rt.key, []

    pending = set()
    pool = ThreadPoolExecutor(max_workers=6)
    try:
        pending = {pool.submit(run_type, rt) for rt in RESOURCE_TYPES}
        while pending:
            # Coalesce fast services into one STS check. A service completing
            # during that check must wait for the next one.
            ready, pending = wait(pending, timeout=0.2 if on_part is not None else None)
            if listing.cancelled.is_set():
                return {"identity": None, "errors": {"identity": "AWS request cancelled"}}
            if not ready and not listing.auth_error:
                continue
            error = listing.verify(context)
            error = listing.auth_error or error
            if error:
                return {"identity": None, "errors": {"identity": error}}
            for future in ready:
                key, rows = future.result()
                for row in rows:
                    row["type"] = key
                result[key] = rows
                if on_part is not None:
                    on_part(key, listing.part(key, rows))
        return result
    finally:
        # Stop in-flight CLI processes as well as queued fetchers. Python
        # joins pool threads at exit even when shutdown(wait=False) is used.
        if pending:
            if listing.processes:
                listing.processes.stop()
            else:
                listing.cancelled.set()
        pool.shutdown(wait=False, cancel_futures=True)


def fetch_more(
    profile: str,
    region: str,
    key: str,
    token: str,
    *,
    owner: AwsConnectionContext | None = None,
    processes: aws_cli.CliProcesses | None = None,
    listing: _Listing | None = None,
) -> dict:
    """The next page of one section, from where ``token`` says the last stopped.

    Returns that section's part: ``rows`` (the new ones only), ``error``,
    ``note`` and the ``token`` for the page after, "" when this was the last.
    """
    listing = listing or _Listing(profile, region, owner=owner, processes=processes)
    rows = BY_KEY[key].fetch(listing.caller(key, token))
    for row in rows:
        row["type"] = key
    return listing.part(key, rows)


class AwsPanel(QWidget):
    """AWS resource browser backed by the user's ``aws`` CLI."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._profile = ""
        self._placeholder_profile = False
        self._renew_target = ""
        self._region = ""
        self._identity: dict | None = None
        self._last_refresh = ""
        self._signing_in: set[str] = set()
        self._preferences = QSettings("Polyglot AI", "Polyglot AI")
        self._filtering = False
        self._overview: dict = self._empty_overview()
        self._details_request = 0
        #: Bumped per refresh: switching profile/region quickly could let an
        #: older fetch finish last and overwrite the newer result.
        self._overview_request = 0
        #: Sections the refresh under way has not heard from yet.
        self._pending: set[str] = set()
        #: ``(refresh, section)`` for each "Load more" still running.
        self._loading_more: set[tuple[int, str]] = set()
        #: A tree rebuilt under an open context menu would delete the row
        #: the menu is for; it waits until the menu has closed.
        self._active_menu: QMenu | None = None
        self._work = _PanelWork()
        self._context = AwsConnectionContext("", "", shutdown=self._work.stopped)
        self._active_login: str | None = None
        self._setup_terminal: AwsSetupWindow | None = None
        self._profile_dialog: ProfileDialog | None = None
        self._checking_identity = False
        self._populate_deferred: bool | None = None
        self._scroll_to = 0
        self._loaded_once = False
        self._current_details_text = ""
        #: The row whose details are showing (for Open in Console / Copy).
        self._details_row: dict | None = None
        #: True when the pane shows that row's describe output (re-run on
        #: refresh), False for an action result or a log tail (kept as is).
        self._details_is_describe = False
        #: (profile, region) the details were fetched with.
        self._details_context: tuple[str, str] = ("", "")
        #: One later refresh after an action, so the settled state shows.
        self._follow_up_timer = QTimer(self)
        self._follow_up_timer.setSingleShot(True)
        self._follow_up_timer.timeout.connect(self._follow_up_refresh)
        self._follow_up_request = 0
        #: Arrowing through the tree would start a describe (a CLI process)
        #: per row passed; wait until the selection settles.
        self._select_timer = QTimer(self)
        self._select_timer.setSingleShot(True)
        self._select_timer.timeout.connect(self._describe_current)
        #: Sections the user collapsed — kept across refreshes.
        self._collapsed: set[str] = set()

        self._expanded: QDialog | None = None
        self._advisor: AdvisorDialog | None = None
        self._setup_ui()
        self._ssm = AwsSessions(self, self._show_session_status)
        QApplication.instance().aboutToQuit.connect(self.shutdown)
        # Parent destruction can bypass closeEvent. This hook touches no Qt objects.
        self.destroyed.connect(self._work.stop)
        self._apply_theme_styles()
        theme.connect_theme_changed(self._apply_theme_styles)

    #: Delay before the follow-up refresh after an action (0 disables it).
    _FOLLOW_UP_REFRESH_MS = 10_000
    #: How long the selection must rest before its details are fetched.
    _SELECT_DEBOUNCE_MS = 150

    @staticmethod
    def _empty_overview() -> dict:
        return {"errors": {}, "notes": {}, "tokens": {}, **{rt.key: [] for rt in RESOURCE_TYPES}}

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._loaded_once:
            self._loaded_once = True
            self._load_profiles()

    # ── UI ──────────────────────────────────────────────────────────

    def _setup_ui(self) -> None:
        sidebar = QVBoxLayout(self)
        sidebar.setContentsMargins(0, 0, 0, 0)
        self._restore_btn = QPushButton("Restore AWS sidebar")
        self._restore_btn.clicked.connect(self._expand_resources)
        self._restore_btn.hide()
        sidebar.addWidget(self._restore_btn)
        self._browser = QWidget()
        sidebar.addWidget(self._browser)
        layout = QVBoxLayout(self._browser)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._header = QWidget()
        self._header.setObjectName("awsHeader")
        self._header.setFixedHeight(36)
        h = QHBoxLayout(self._header)
        h.setContentsMargins(12, 0, 8, 0)
        self._title = QLabel("AWS")
        h.addWidget(self._title)
        h.addStretch()
        self._connection = QToolButton()
        self._connection.setText("Connection")
        self._connection.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self._connection)
        self._add_action = menu.addAction("Add AWS account…", self._open_setup)
        self._manage_action = menu.addAction(
            "Manage profiles…", lambda: self._open_setup(manage=True)
        )
        menu.addSeparator()
        self._test_action = menu.addAction("Test connection", self._test_connection)
        self._reload_action = menu.addAction("Reload profiles", self._load_profiles)
        self._sso_action = menu.addAction("Sign in with AWS SSO", self._sign_in)
        self._production_action = menu.addAction("Mark account as production")
        self._production_action.setCheckable(True)
        self._production_action.triggered.connect(self._mark_production)
        menu.aboutToShow.connect(self._update_connection_menu)
        self._connection.setMenu(menu)
        h.addWidget(self._connection)
        self._refresh_btn = make_icon_button(shared_icons.draw_refresh_icon(), "Refresh")
        self._refresh_btn.clicked.connect(self._refresh)
        h.addWidget(self._refresh_btn)
        self._expand_btn = make_icon_button(shared_icons.draw_expand_icon(), "Expand resources")
        self._expand_btn.setAccessibleName("Expand or restore AWS resources")
        self._expand_btn.clicked.connect(self._expand_resources)
        h.addWidget(self._expand_btn)
        layout.addWidget(self._header)

        self._selector_bar = QWidget()
        self._selector_bar.setObjectName("awsSelectorBar")
        self._selector_bar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        sel = QVBoxLayout(self._selector_bar)
        sel.setContentsMargins(8, 4, 8, 4)
        sel.setSpacing(4)

        # Stack controls in the sidebar and pair related fields in the full window.
        self._selector_rows = [QBoxLayout(QBoxLayout.Direction.TopToBottom) for _ in range(3)]
        selectors, account, filters = self._selector_rows
        for row in self._selector_rows:
            sel.addLayout(row)
        prof_row = QHBoxLayout()
        self._profile_label = QLabel("Profile:")
        self._profile_label.setFixedWidth(60)
        prof_row.addWidget(self._profile_label)
        self._profile_combo = QComboBox()
        self._profile_combo.currentTextChanged.connect(self._on_profile_changed)
        prof_row.addWidget(self._profile_combo, stretch=1)
        selectors.addLayout(prof_row, 1)

        region_row = QHBoxLayout()
        self._region_label = QLabel("Region:")
        self._region_label.setFixedWidth(60)
        region_row.addWidget(self._region_label)
        self._region_combo = QComboBox()
        self._region_combo.setEditable(True)
        self._region_combo.addItems(aws_cli.REGIONS)
        # Not ``currentTextChanged``: in an editable combo that fires on
        # every keystroke, so typing "eu-west-3" started nine refreshes
        # against half-typed regions. Act on a pick from the list, or on
        # Enter / leaving the field.
        self._region_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._region_combo.activated.connect(
            lambda _index: self._on_region_changed(self._region_combo.currentText())
        )
        self._region_combo.lineEdit().editingFinished.connect(
            lambda: self._on_region_changed(self._region_combo.currentText())
        )
        region_row.addWidget(self._region_combo, stretch=1)
        selectors.addLayout(region_row, 1)

        self._identity_label = QLabel("")
        self._identity_label.setTextFormat(Qt.TextFormat.PlainText)
        self._identity_label.setWordWrap(True)
        self._identity_label.hide()
        account.addWidget(self._identity_label, 2)

        self._badge = QLabel()
        self._badge.setWordWrap(True)
        self._badge.hide()
        account.addWidget(self._badge, 1)
        self._advisor_btn = QPushButton("Costs and usage…")
        self._advisor_btn.setToolTip("See costs, idle recommendations and observed activity")
        self._advisor_btn.clicked.connect(self._open_advisor)
        account.addWidget(self._advisor_btn)
        self._group = QComboBox()
        self._group.addItem("All resources", "")
        for name in _GROUPS:
            self._group.addItem(name, name)
        self._group.setAccessibleName("Resource group")
        self._group.currentIndexChanged.connect(lambda: self._apply_filter(self._filter.text()))
        for combo in (self._profile_combo, self._region_combo, self._group):
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
            )
        filters.addWidget(self._group, 1)
        self._filter = LocalFilter()
        self._filter.setPlaceholderText("Filter resources…")
        self._filter.setClearButtonEnabled(True)
        self._filter.textChanged.connect(self._apply_filter)
        filters.addWidget(self._filter, 2)
        layout.addWidget(self._selector_bar)

        self._wait = IdentityWait()
        self._wait.interrupted.connect(self._interrupt_identity)
        self._refresh_wait = QVBoxLayout()
        sel.addLayout(self._refresh_wait)
        self._refresh_wait.addWidget(self._wait)
        self._refresh_notice = QLabel()
        self._refresh_notice.setWordWrap(True)
        self._refresh_notice.hide()
        sel.addWidget(self._refresh_notice)
        self._recovery = AwsRecovery()
        for method, button in self._recovery.setup.items():
            button.clicked.connect(lambda _, choice=method: self._open_setup(method=choice))
        self._recovery.add_account.clicked.connect(self._open_setup)
        self._recovery.cancel_setup.clicked.connect(self._cancel_setup)
        self._recovery.login.clicked.connect(self._sign_in)
        self._recovery.renew.clicked.connect(self._renew_console)
        self._recovery.check.clicked.connect(self._test_connection)
        self._recovery.refresh.clicked.connect(self._refresh)
        self._recovery.switch.clicked.connect(self._profile_combo.showPopup)
        self._recovery.reload.clicked.connect(self._load_profiles)
        self._recovery.copy.clicked.connect(self._copy_diagnostics)
        self._recovery.ai.clicked.connect(self._diagnose_with_ai)
        layout.addWidget(self._recovery, stretch=1)
        self._splitter = QSplitter(Qt.Orientation.Vertical)

        self._tree = QTreeWidget()
        self._tree.setWordWrap(True)
        self._tree.setHeaderLabels(["Resource", "Status", "Info"])
        self._tree.setColumnWidth(0, 200)
        self._tree.setColumnWidth(1, 110)  # fits "ap-southeast-2", "2 subscribers"
        # Section rows carry their own ▾/▸ in the text: the theme's branch
        # arrows are invisible on the dark background, so a collapsed
        # section looked empty with no way back. One click toggles it.
        self._tree.setRootIsDecorated(False)
        self._tree.setExpandsOnDoubleClick(False)
        self._tree.setIndentation(14)
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._show_context_menu)
        self._tree.currentItemChanged.connect(self._on_current_item_changed)
        self._tree.itemClicked.connect(self._on_item_clicked)
        self._tree.itemExpanded.connect(lambda it: self._on_section_toggled(it, True))
        self._tree.itemCollapsed.connect(lambda it: self._on_section_toggled(it, False))

        # The services with nothing in them, under the tree. A label wraps;
        # as a tree row the list was cut off after the first few names.
        self._no_matches = QLabel("No matching resources")
        self._no_matches.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._no_matches.hide()
        self._empty_note = QLabel("")
        self._empty_note.setWordWrap(True)
        self._empty_note.setVisible(False)
        listing = QWidget()
        listing_layout = QVBoxLayout(listing)
        listing_layout.setContentsMargins(0, 0, 0, 0)
        listing_layout.setSpacing(0)
        listing_layout.addWidget(self._no_matches)
        listing_layout.addWidget(self._tree, stretch=1)
        listing_layout.addWidget(self._empty_note)
        self._splitter.addWidget(listing)

        details = QWidget()
        d = QVBoxLayout(details)
        d.setContentsMargins(0, 0, 0, 0)
        d.setSpacing(0)
        self._details_header = QWidget()
        self._details_header.setObjectName("awsDetailsHeader")
        self._details_header.setFixedHeight(28)
        dh = QHBoxLayout(self._details_header)
        dh.setContentsMargins(8, 0, 4, 0)
        self._details_title = QLabel("DETAILS")
        dh.addWidget(self._details_title)
        dh.addStretch()
        from polyglot_ai.ui.panels import nav_icons

        self._console_btn = make_icon_button(
            shared_icons.draw_popout_icon(), "Open in the AWS Console"
        )
        self._console_btn.clicked.connect(lambda: self._open_console(self._details_row))
        self._console_btn.setEnabled(False)
        dh.addWidget(self._console_btn)
        self._ai_btn = make_icon_button(nav_icons.make_chat_icon(), "Send these details to the AI")
        self._ai_btn.clicked.connect(self._send_details_to_ai)
        dh.addWidget(self._ai_btn)
        expand_btn = make_icon_button(shared_icons.draw_expand_icon(), "Open in a full window")
        expand_btn.clicked.connect(self._open_details_window)
        dh.addWidget(expand_btn)
        d.addWidget(self._details_header)

        self._details = QPlainTextEdit()
        self._details.setReadOnly(True)
        # The system fixed-width font: a bare "Monospace" family doesn't
        # resolve everywhere, and the summary's aligned columns need it.
        from PyQt6.QtGui import QFontDatabase

        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        mono.setPointSize(10)
        self._details.setFont(mono)
        self._details.setPlaceholderText("Click a resource to view details")
        # What the AI reads when it looks at this panel (ui/panel_text.py).
        self._details.ai_text = self._details_for_ai
        d.addWidget(self._details)
        self._splitter.addWidget(details)
        self._splitter.setSizes([300, 180])
        layout.addWidget(self._splitter)

        self._session_status = QLabel()
        self._session_status.setTextFormat(Qt.TextFormat.PlainText)
        self._session_status.setWordWrap(True)
        self._session_status.setContentsMargins(8, 5, 8, 5)
        self._session_status.hide()
        layout.addWidget(self._session_status)

        self._status_label = QLabel("  AWS: checking...")
        self._status_label.setTextFormat(Qt.TextFormat.PlainText)
        self._status_label.setFixedHeight(24)
        self._status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        layout.addWidget(self._status_label)

        # The live browser moves into a QDialog when expanded. Return in an
        # editor must never also activate Cancel, Refresh or a recovery action.
        for button in self._browser.findChildren(QPushButton):
            button.setAutoDefault(False)

    def _apply_theme_styles(self) -> None:
        self._header.setStyleSheet(
            f"#awsHeader {{ background: {tc.get('bg_surface')}; "
            f"border-bottom: 1px solid {tc.get('border_secondary')}; }}"
        )
        self._title.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; font-weight: 600; color: {tc.get('text_tertiary')}; "
            "letter-spacing: 0.5px; background: transparent;"
        )
        self._selector_bar.setStyleSheet(f"#awsSelectorBar {{ background: {tc.get('bg_base')}; }}")
        combo = (
            f"QComboBox {{ background: {tc.get('bg_input')}; color: {tc.get('text_primary')}; "
            f"border: 1px solid {tc.get('border_card')}; border-radius: 3px; "
            f"padding: 3px 8px; font-size: {tc.FONT_SM}px; }}"
            f"QComboBox::drop-down {{ border: none; width: 20px; }}"
            f"QComboBox::down-arrow {{ image: none; border-left: 4px solid transparent; "
            f"border-right: 4px solid transparent; border-top: 5px solid {tc.get('text_secondary')}; "
            f"margin-right: 6px; }}"
        )
        self._recovery.apply_theme()
        self._wait.apply_theme()
        self._refresh_notice.setStyleSheet(
            f"color: {tc.get('text_secondary')}; font-size: {tc.FONT_SM}px;"
        )
        self._group.setStyleSheet(combo)
        self._profile_combo.setStyleSheet(combo)
        self._region_combo.setStyleSheet(combo)
        label = f"color: {tc.get('text_muted')}; font-size: {tc.FONT_XS}px;"
        self._profile_label.setStyleSheet(label)
        self._region_label.setStyleSheet(label)
        self._identity_label.setStyleSheet(
            f"color: {tc.get('text_tertiary')}; font-size: {tc.FONT_XS}px; padding: 2px 0;"
        )
        self._show_identity()
        self._filter.setStyleSheet(
            f"QLineEdit {{ background: {tc.get('bg_input')}; color: {tc.get('text_primary')}; "
            f"border: 1px solid {tc.get('border_card')}; border-radius: 3px; "
            f"padding: 3px 8px; font-size: {tc.FONT_SM}px; }}"
        )
        self._splitter.setStyleSheet(
            f"QSplitter::handle {{ background: {tc.get('border_secondary')}; height: 2px; }}"
        )
        self._tree.setStyleSheet(
            f"QTreeWidget {{ background: {tc.get('bg_base')}; color: {tc.get('text_primary')}; "
            f"border: none; font-size: {tc.FONT_SM}px; }}"
            f"QTreeWidget::item {{ padding: 2px; }}"
            f"QTreeWidget::item:selected {{ background: {tc.get('bg_active')}; }}"
            f"QHeaderView::section {{ background: {tc.get('bg_surface')}; "
            f"color: {tc.get('text_heading')}; border: 1px solid {tc.get('border_secondary')}; "
            f"padding: 3px; font-size: {tc.FONT_XS}px; font-weight: 600; }}"
        )
        self._empty_note.setStyleSheet(
            f"color: {tc.get('text_muted')}; background: {tc.get('bg_base')}; "
            f"font-size: {tc.FONT_XS}px; padding: 4px 8px;"
        )
        self._details_header.setStyleSheet(
            f"#awsDetailsHeader {{ background: {tc.get('bg_surface')}; "
            f"border-top: 1px solid {tc.get('border_secondary')}; }}"
        )
        self._details_title.setStyleSheet(
            f"color: {tc.get('text_tertiary')}; font-size: {tc.FONT_XS}px; "
            "font-weight: 600; background: transparent;"
        )
        # The font has to be in the stylesheet: the app theme's stylesheet
        # sets a proportional font on every widget, overriding setFont(),
        # and the summary's columns only line up in a fixed-width font.
        self._details.setStyleSheet(
            f"QPlainTextEdit {{ background: {tc.get('bg_base')}; "
            f"color: {tc.get('text_primary')}; border: none; padding: 4px; "
            f"font-family: '{self._details.font().family()}', 'JetBrains Mono', "
            f"'DejaVu Sans Mono', 'Fira Code', monospace; font-size: {tc.FONT_SM}px; }}"
        )
        self._session_status.setStyleSheet(
            f"font-size: {tc.FONT_SM}px; color: {tc.get('text_primary')}; "
            f"background: {tc.get('bg_surface')}; border-top: 1px solid {tc.get('border_secondary')};"
        )
        self._status_label.setStyleSheet(
            f"font-size: {tc.FONT_XS}px; color: {tc.get('text_muted')}; "
            f"background: {tc.get('bg_surface')}; padding-left: 8px;"
        )

    # ── Profiles / regions ──────────────────────────────────────────

    def _expand_resources(self) -> None:
        """Move the live browser, never a second copy of the account or listing."""
        if self._expanded:
            self._expanded.close()
            return
        window = QDialog(self)
        window.setWindowTitle("AWS resources")
        window.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        window.resize(1140, 760)
        self._expanded = window
        layout = QVBoxLayout(window)
        layout.setContentsMargins(0, 0, 0, 0)
        widths = [self._tree.columnWidth(i) for i in (0, 1)]
        sizes = self._splitter.sizes()
        layout.addWidget(self._browser)
        self._browser.show()
        self._restore_btn.show()
        for row in self._selector_rows:
            row.setDirection(QBoxLayout.Direction.LeftToRight)
            row.setSpacing(12)
        self._splitter.setOrientation(Qt.Orientation.Horizontal)
        self._splitter.setSizes([665, 475])
        self._tree.setColumnWidth(0, 315)
        self._tree.setColumnWidth(1, 135)
        self._expand_btn.setIcon(shared_icons.draw_collapse_icon())
        self._expand_btn.setToolTip("Restore AWS sidebar")

        def restore():
            self._expanded = None
            self._restore_btn.hide()
            for row in self._selector_rows:
                row.setDirection(QBoxLayout.Direction.TopToBottom)
                row.setSpacing(4)
            self.layout().addWidget(self._browser)
            self._browser.show()
            self._splitter.setOrientation(Qt.Orientation.Vertical)
            if all(sizes):
                self._splitter.setSizes(sizes)
            for i, width in enumerate(widths):
                self._tree.setColumnWidth(i, width)
            self._expand_btn.setIcon(shared_icons.draw_expand_icon())
            self._expand_btn.setToolTip("Expand resources")

        window.finished.connect(restore)
        window.show()

    def _open_advisor(self) -> None:
        if self._advisor:
            self._show_identity()
            self._advisor.raise_()
            self._advisor.activateWindow()
            return
        context = self._context
        if (
            self._checking_identity
            or self._pending
            or not context.can_dispatch()
            or not self._last_refresh
        ):
            self._status_label.setText(
                "  Wait for a verified resource listing before opening costs and usage."
            )
            return
        dialog = AdvisorDialog(self, context)
        self._advisor = dialog
        self._show_identity()
        processes = aws_cli.CliProcesses()
        dialog.destroyed.connect(processes.stop)

        def closed():
            processes.stop()
            if self._advisor is dialog:
                self._advisor = None

        def request():
            if self._advisor is not dialog or dialog.busy:
                return
            if not context.owns(self._context) or not context.can_dispatch():
                dialog.reject()
                return
            self._show_identity()
            overview = self._overview
            end = datetime.now(UTC).date()
            selected = dialog.begin()

            def finish(result):
                if self._advisor is dialog:
                    self._show_identity()
                    dialog.finish(result, end)

            self._run_connected(
                lambda run: aws_advisor.report(run, context, overview, end, selected),
                finish,
                lambda exc: finish({}),
                name="aws-advisor",
                processes=processes,
            )

        dialog.finished.connect(closed)
        dialog.requested.connect(request)
        dialog.show()

    def _show_recovery(self, show: bool) -> None:
        self._recovery.setVisible(show)
        self._splitter.setVisible(not show)
        self._filter.setVisible(not show)
        self._group.setVisible(not show)

    def _show_session_status(self, text: str) -> None:
        self._session_status.setText(text.strip())
        self._session_status.setVisible(bool(text))

    def _replace_overview(self) -> None:
        if self._advisor:
            self._advisor.reject()
        self._wait.stop()
        self._advisor_btn.setEnabled(True)
        self._refresh_notice.hide()
        self._work.replace_overview()
        self._overview_request += 1

    def _run_identity_check(
        self, listing, work, done, failed, *, test_only: bool, retrying: bool
    ) -> None:
        # Keep Cancel next to the prompt, or above the existing tree on refresh.
        slot = self._refresh_wait if self._recovery.isHidden() else self._recovery.wait_slot
        if slot.indexOf(self._wait) < 0:
            slot.addWidget(self._wait)
        attempt = IdentityAttempt(test_only, retrying)
        listing.attempt = attempt
        self._wait.start(attempt)
        request = self._overview_request

        def deliver(result):
            if request != self._overview_request:
                return
            if attempt.stage == "timeout" and self._wait.timer.isActive():
                self._interrupt_identity(True)
                return
            done(result)

        def on_error(exc):
            if request != self._overview_request:
                return
            if self._wait.timer.isActive():
                self._connection_error(
                    Issue(
                        "worker",
                        "Connection check failed locally",
                        "Polyglot encountered an error while checking the AWS profile. Retry or check the application log.",
                    ),
                    retry_test=test_only,
                )
            else:
                failed(exc)

        try:
            if not test_only:
                self._ssm.cancel_pending()
            run_in_thread(
                work,
                deliver,
                on_error,
                owner=self,
                name="aws-test" if test_only else "aws-overview",
            )
        except Exception:
            # Startup can fail before the worker has a chance to call failed().
            logger.exception("Could not start AWS identity check")
            self._connection_error(
                Issue(
                    "startup",
                    "Could not start the connection check",
                    "Restart Polyglot AI and retry. If this continues, check the application log.",
                ),
                retry_test=test_only,
            )

    def shutdown(self) -> None:
        """Permanently retire this panel before shutdown pumps the event loop again."""
        if self._work.stopped.is_set():
            return
        self._wait.stop()
        self._work.stop()
        if self._expanded:
            self._expanded.close()
        if self._profile_dialog:
            self._profile_dialog.reject()
        self._overview_request += 1
        self._pending.clear()
        self._signing_in.clear()
        self._clear_resources()

    def _interrupt_identity(self, timed_out: bool) -> None:
        """Stop only this connection attempt, including any pending automatic retry."""
        if not self._wait.timer.isActive():
            return
        attempt = self._wait.attempt
        if timed_out and not attempt.retrying and attempt.stage != "returned":
            # Both entry points replace the process group and invalidate all
            # callbacks from this request before starting the next one.
            if attempt.test_only:
                self._test_connection(retrying=True)
            else:
                self._refresh(retrying=True)
            return
        issue = (
            attempt.deadline_issue()
            if timed_out
            else Issue(
                "cancelled",
                "Connection cancelled",
                "Try again when ready or choose a different profile.",
            )
        )
        if self._last_refresh and self._context.can_dispatch():
            # A refresh can be cancelled without losing the last verified
            # listing or closing an established session for the same caller.
            self._replace_overview()
            self._checking_identity = False
            self._pending.clear()
            self._populate_tree(final=False)
            if timed_out:
                self._refresh_notice.setText(issue.hint)
                self._refresh_notice.show()
            reason = "timed out" if timed_out else "cancelled"
            self._status_label.setText(f"  Refresh {reason} · showing prior results")
            return
        self._connection_error(issue, retry_test=attempt.test_only)

    def _connection_error(self, error: str | Issue, *, retry_test: bool = False) -> None:
        # Discard outstanding overview and detail callbacks before showing recovery.
        self._replace_overview()
        self._checking_identity = False
        self._pending.clear()
        self._clear_resources()
        issue = error if isinstance(error, Issue) else diagnose(error)
        recovery = aws_cli.login_recovery(self._profile, issue)
        sso, session = recovery.sso, recovery.session
        self._renew_target = recovery.console
        hint = issue.hint
        if recovery.console:
            hint = "Sign in again with AWS Console for this profile. Polyglot will verify the account and reload resources."
        if sso and issue.offers_login and issue.kind != "login":
            hint = f"Sign in with AWS SSO using {sso}, then return here. The panel will reconnect automatically."
        self._recovery.display(
            issue.title,
            hint,
            issue=issue,
            sso=sso,
            console=recovery.console,
            waiting_session=session if issue.offers_login and session in self._signing_in else "",
            retry_test=retry_test,
            onboarding=recovery.onboarding,
        )
        if self._profile_combo.count() <= 1:
            self._recovery.switch.hide()
        self._show_recovery(True)
        status = "Credentials missing · aws configure" if recovery.onboarding else issue.title
        self._status_label.setText(f"  {status}")
        self._show_hint(hint)

    def _copy_diagnostics(self) -> None:
        self._copy_text(self._recovery.diagnostic.text())
        self._status_label.setText("  Diagnostics copied")

    def _diagnose_with_ai(self) -> None:
        diagnostic = self._recovery.diagnostic.text()
        if not diagnostic or not self._ask(
            "Ask AI to diagnose",
            f"Prepare this chat draft? Review it before sending.\n\n{diagnostic}",
        ):
            return
        self._draft_chat(
            f"Help troubleshoot this AWS CLI connection. Suggest read-only steps.\n\n{diagnostic}"
        )

    def _start_connection(self, title: str, hint: str, *, setting_up: bool = False) -> int:
        self._replace_overview()
        self._pending.clear()
        self._clear_resources()
        self._recovery.display(title, hint, setting_up=setting_up)
        self._show_recovery(True)
        self._status_label.setText(f"  {title}")
        return self._overview_request

    def _test_connection(self, *, retrying: bool = False) -> None:
        if self._work.stopped.is_set() or self._active_login:
            return
        request = self._start_connection(
            "Retrying connection test…" if retrying else "Testing connection…",
            "Checking this profile with AWS STS. No resources will be loaded.",
        )
        listing = _Listing(self._profile, self._region, processes=self._work.overview)

        def done(identity):
            if request != self._overview_request:
                return
            if not identity:
                self._connection_error(listing.result["errors"]["identity"])
                return
            self._set_identity(identity, checked_at=listing.checked_at)
            self._recovery.display(
                "Connection verified",
                "Identity check passed. Load resources when ready.",
                connected=True,
            )
            self._status_label.setText("  Connected · identity only")
            self._wait.stop()

        self._run_identity_check(
            listing,
            listing.identity,
            done,
            lambda exc: self._connection_failed(request),
            test_only=True,
            retrying=retrying,
        )

    def _connection_failed(self, request: int) -> None:
        if request == self._overview_request:
            self._connection_error("Connection failed")

    def _login_controls(self, session: str | None) -> None:
        self._active_login = session
        for control in (
            self._refresh_btn,
            self._test_action,
            self._reload_action,
            self._add_action,
            self._manage_action,
        ):
            control.setEnabled(not session)

    def _renew_console(self) -> None:
        if not self._renew_target or self._renew_target != aws_cli.console_target(self._profile):
            self._connection_error("Profile could not be found")
            return
        self._open_setup(method=CONSOLE, manage=True, renew=self._renew_target)

    def _open_setup(
        self, *, method: SetupMethod | None = None, manage: bool = False, renew: str = ""
    ) -> None:
        if self._work.stopped.is_set() or self._active_login or self._profile_dialog:
            return
        if self._signing_in:
            self._status_label.setText("  Finish the current SSO sign-in first")
            return
        try:
            runtime = aws_cli.CliRuntime.capture()
        except OSError:
            self._connection_error("AWS CLI not installed")
            return
        profiles = aws_cli.profiles(runtime=runtime)
        selected = self._profile
        if renew and renew not in profiles:
            self._connection_error("Profile could not be found")
            return
        dialog = ProfileDialog(
            self,
            runtime,
            profiles,
            renew or selected,
            method,
            manage=manage and bool(profiles),
            renew=bool(renew),
        )
        self._profile_dialog = dialog

        def finished(result):
            self._profile_dialog = None
            dialog.deleteLater()
            if not result or self._work.stopped.is_set() or self._active_login or self._signing_in:
                return
            choice = dialog.method.currentData()
            if choice is None:
                self._load_profiles(target=dialog.name)
            else:
                if renew and (
                    choice != CONSOLE or dialog.name != renew or selected != self._profile
                ):
                    return
                self._start_setup(
                    runtime,
                    choice,
                    dialog.name,
                    dialog.approved_existing,
                    resume=selected if renew else "",
                    approved_chain=aws_cli.login_chain(selected, profiles) if renew else (),
                )

        dialog.finished.connect(finished)
        dialog.open()

    def _cancel_setup(self) -> None:
        if self._setup_terminal:
            self._setup_terminal.close()

    def _start_setup(
        self,
        runtime,
        method: SetupMethod,
        name: str,
        approved: aws_cli.Profile | None,
        *,
        resume: str = "",
        approved_chain: tuple[aws_cli.Profile, ...] = (),
    ) -> None:
        if self._work.stopped.is_set() or self._active_login or self._signing_in:
            return
        args = setup_arguments(method, name)
        request = self._start_connection(
            "Setting up AWS…",
            f"Follow the prompts for “{name}” in the AWS terminal. Keep keys and browser codes private.",
            setting_up=True,
        )
        self._login_controls("setup")
        window = AwsSetupWindow(self, f"AWS · {method.label} · {name}")
        self._setup_terminal = window

        def check_launch():
            if self._work.stopped.is_set() or self._setup_terminal is not window:
                raise RuntimeError("Setup cancelled")
            # A profile may have appeared since the dialog was opened.
            catalog = aws_cli.profiles(strict=True, runtime=runtime)
            current = catalog.get(name)
            if (
                current != approved
                or (current and current.conflict(method.provider))
                or (
                    resume
                    and (
                        not approved_chain
                        or approved_chain[-1] != current
                        or aws_cli.login_chain(resume, catalog) != approved_chain
                    )
                )
            ):
                raise ValueError("Profile changed")

        def complete(outcome):
            if self._setup_terminal is not window or request != self._overview_request:
                return
            self._setup_terminal = None
            self._login_controls(None)
            if outcome == "success":
                self._load_profiles(
                    target=resume or name, renewal=approved_chain if resume else None
                )
            elif outcome == "cancelled":
                self._connection_error(
                    Issue(
                        "setup",
                        "Setup cancelled",
                        "Check saved profiles before trying again. The CLI may already have saved settings.",
                    )
                )
            else:
                self._connection_error(
                    Issue(
                        "setup",
                        "AWS setup did not finish",
                        "Check your AWS CLI version and sign-in permissions. Choose Add AWS account to try again.",
                    )
                )

        window.completed.connect(complete)
        try:
            window.start(runtime, args, check_launch)
        except (OSError, RuntimeError, ImportError, ValueError) as exc:
            if self._setup_terminal is not window:
                return
            self._setup_terminal = None
            window.close()
            hint = (
                "The profile list changed or could not be read. Reload profiles before trying again."
                if isinstance(exc, ValueError)
                else "Check that the AWS CLI and an interactive terminal are available."
            )
            self._connection_error(Issue("setup", "Cannot start AWS setup", hint))

    def _sign_in(self) -> None:
        profile = self._profile
        sso, session = aws_cli.sso_target(profile)
        if (
            self._work.stopped.is_set()
            or self._active_login
            or not sso
            or session in self._signing_in
        ):
            return
        approved_chain = aws_cli.login_chain(profile, aws_cli.profiles())
        self._signing_in.add(session)
        self._start_connection(
            "Waiting for sign-in…", f"Complete sign-in for {sso} in your browser."
        )
        self._login_controls(session)
        owner = self._context

        def done(success):
            if self._work.stopped.is_set():
                return
            self._signing_in.discard(session)
            if owner.retired.is_set() or self._active_login != session:
                if aws_cli.sso_target(self._profile)[1] == session:
                    self._recovery.shared_login_finished(session, success)
                    self._update_connection_menu()
                return
            self._login_controls(None)
            if aws_cli.login_chain(profile, aws_cli.profiles()) != approved_chain:
                self._connection_error("Profile could not be found")
            elif success:
                self._refresh()
            else:
                self._connection_error("SSO login failed")

        # SSO belongs to the approved session. Switching the visible profile
        # must not cancel it or redirect the login to the new selection.
        run_in_thread(
            lambda: (
                not self._work.stopped.is_set()
                and aws_cli.sso_target(profile) == (sso, session)
                and aws_cli.login_chain(profile, aws_cli.profiles(strict=True)) == approved_chain
                and aws_cli.sign_in(sso, processes=self._work.processes)
            ),
            done,
            lambda exc: done(False),
            owner=self,
            name="aws-login",
        )

    def _load_profiles(
        self, *, target: str = "", renewal: tuple[aws_cli.Profile, ...] | None = None
    ) -> None:
        if self._work.stopped.is_set() or self._active_login:
            return
        request = self._start_connection("Reading profiles…", "Checking AWS CLI configuration.")
        if not aws_cli.aws_available():
            self._connection_error("AWS CLI not installed")
            return
        # An empty first-run selector is not evidence of a real default profile.
        previous = "" if self._placeholder_profile else self._profile
        region = self._region

        def work():
            profiles = aws_cli.list_profiles()
            chosen = target or (
                previous if previous in profiles else next(iter(profiles), "default")
            )
            return profiles, chosen, aws_cli.profile_region(chosen) or "us-east-1"

        def done(result):
            if request != self._overview_request:
                return
            profiles, chosen, configured = result
            if renewal is not None:
                # Recheck the entire destination after the interactive login
                # and local reload, before publishing it or contacting AWS.
                try:
                    chain = aws_cli.login_chain(chosen, aws_cli.profiles(strict=True))
                except ValueError:
                    chain = ()
                if not chain or chain != renewal or chain[-1].providers != {"AWS Console"}:
                    self._connection_error(
                        Issue(
                            "profile",
                            "AWS sign-in profile changed",
                            "The account or role changed or could not be verified. Reload profiles and check the destination before connecting.",
                        )
                    )
                    return
            removed = (target or previous) and (target or previous) not in profiles
            self._profile_combo.blockSignals(True)
            self._profile_combo.clear()
            self._profile_combo.addItems(profiles)
            if removed:
                # Never silently send requests to another account when a profile disappears.
                self._profile = self._profile or target
                if self._profile not in profiles:
                    self._profile_combo.insertItem(0, self._profile)
                self._profile_combo.setCurrentText(self._profile)
                self._profile_combo.blockSignals(False)
                if target:
                    self._connection_error(
                        Issue(
                            "setup",
                            "Profile unavailable",
                            "The requested profile was not found. Reload profiles to check what the AWS CLI saved.",
                        )
                    )
                else:
                    self._connection_error("Profile could not be found")
                return
            self._placeholder_profile = not profiles
            if not profiles:
                self._profile_combo.addItem("default")
            self._profile_combo.setCurrentText(chosen)
            self._profile_combo.blockSignals(False)
            self._profile = chosen
            self._region = (
                region
                if (not target or renewal is not None) and previous == chosen and region
                else configured
            )
            self._show_region()
            self._publish_context()
            if not profiles:
                self._recovery.display(
                    "Connect to AWS",
                    "Choose how to sign in. The AWS CLI will guide you in a dedicated terminal.",
                    onboarding=True,
                )
                self._status_label.setText("  No local AWS profiles found")
                self._show_hint("Connect to AWS")
                return
            self._refresh()

        run_in_thread(
            work,
            done,
            lambda exc: self._connection_failed(request),
            owner=self,
            name="aws-profiles",
        )

    def _on_profile_changed(self, text: str) -> None:
        if text and text != self._profile:
            self._placeholder_profile = False
            self._profile = text
            region = aws_cli.profile_region(text)
            if region:
                self._region_combo.setCurrentText(region)
                self._region = region
            self._context_changed()

    def _on_region_changed(self, text: str) -> None:
        text = text.strip().lower()
        if text and text != self._region and _REGION_RE.fullmatch(text):
            self._region = text
            self._show_region()
            self._context_changed()
            return
        if text and text != self._region:
            self._status_label.setText(
                f"  “{text}” isn't an AWS region name (expected something like eu-west-1)"
                f" — still on {self._region or 'no region'}"
            )
        # Whatever was typed and refused must not stay in the field: every
        # action goes to ``self._region``, and a field naming another
        # region had "Stop instance" confirmed against the wrong one.
        self._show_region()

    def _show_region(self) -> None:
        """Put the region in use back in the field."""
        if self._region_combo.currentText() != self._region:
            self._region_combo.blockSignals(True)
            self._region_combo.setCurrentText(self._region)
            self._region_combo.blockSignals(False)

    def _publish_context(self) -> None:
        """Tell the AI's AWS tools which profile and region are on screen."""
        from polyglot_ai.core import panel_state

        panel_state.set_aws_context(self._profile, self._region)

    def _context_changed(self) -> None:
        """Profile or region switched: nothing on screen belongs to it.

        The old rows must go before the new listing arrives — a right-click
        on one would run its action against the new account — and so must
        the details, which the Console button and "Send to AI" would
        otherwise attribute to the new profile and region.
        """
        self._publish_context()
        self._replace_overview()
        self._pending.clear()
        self._clear_resources()
        self._refresh()

    def _clear_resources(self) -> None:
        """Invalidate old resources without cancelling the incoming identity's refresh."""
        if self._advisor:
            self._advisor.reject()
        if self._setup_terminal:
            window, self._setup_terminal = self._setup_terminal, None
            window.close()
        self._context = self._context.invalidate(self._profile, self._region)
        self._ssm.reset()
        self._status_label.clear()
        for window in self.findChildren(QWidget, "awsDetailsWindow"):
            window.close()
        self._checking_identity = False
        self._login_controls(None)
        self._loading_more.clear()
        self._populate_deferred = None
        if self._active_menu is not None:
            self._active_menu.close()
        self._details_context = ("", "")
        self._details_request += 1  # drop a describe that is still in flight
        self._follow_up_timer.stop()
        self._select_timer.stop()
        self._details_row = None
        self._details_is_describe = False
        self._console_btn.setEnabled(False)
        self._details_title.setText("DETAILS")
        self._details.setPlainText("")
        self._current_details_text = ""
        self._overview = self._empty_overview()
        # clear() leaves the old account's query recoverable via Undo.
        self._filter.setText("")
        self._group.setCurrentIndex(0)
        self._update_group_counts()
        self._identity = None
        self._last_refresh = ""
        self._show_identity()
        self._show_hint("Loading…")

    def _set_identity(
        self,
        identity: dict | None,
        *,
        checked_at: int | None = None,
        checks: CallerChecks | None = None,
    ) -> None:
        self._checking_identity = False
        if not valid_identity(identity):
            self._connection_error("Invalid AWS caller identity")
            return
        if (self._profile, self._region) != (self._context.profile, self._context.region) or (
            self._identity and not self._context.matches(identity)
        ):
            self._clear_resources()
        self._placeholder_profile = False
        self._identity = identity
        self._context = self._context.verified(
            identity, self._is_production(), checked_at=checked_at, checks=checks
        )
        self._show_identity()

    def _run_connected(
        self,
        work,
        done,
        failed,
        *,
        name: str,
        change: bool = False,
        details: bool = False,
        explicit: bool = False,
        ssm_target: str = "",
        processes: aws_cli.CliProcesses | None = None,
    ) -> None:
        """Guard reads, confirmed CLI changes and dedicated Session Manager launches."""
        if self._work.stopped.is_set():
            return
        context = self._context
        if not context.authenticated or (context.profile, context.region) != (
            self._profile,
            self._region,
        ):
            self._connection_error("Invalid AWS caller identity")
            return
        overview = self._overview_request
        detail = self._details_request
        listing = _Listing(
            context.profile,
            context.region,
            owner=context,
            processes=processes or self._work.processes,
        )
        launch = _ConfirmedCommand(context, self._preferences, listing) if change else None

        def guarded():
            if not context.authenticated:
                return "AWS identity changed", None
            if (launch is not None or ssm_target) and not context.can_dispatch(
                listing.requested_at
            ):
                return _Superseded("Caller check superseded. Confirm again."), None
            if launch is not None:
                try:
                    return "", work(launch)
                except _DispatchBlocked as exc:
                    return exc, None
            try:
                runtime = aws_cli.CliRuntime.capture() if ssm_target else None
            except FileNotFoundError:
                return "AWS CLI not installed", None
            listing.runtime = runtime
            error = listing.verify(context)
            if error or ssm_target:
                return error, runtime
            try:
                listing.check_dispatch()
                result = work(listing)
            except _DispatchBlocked as exc:
                return exc, None
            return listing.verify(context), result

        def current():
            return overview == self._overview_request and (
                not details or detail == self._details_request
            )

        def discard():
            if not context.owns(self._context):
                return True
            # Closing a report cancels presentation, never a rejection already
            # recorded for this caller. A newer verification still wins.
            if listing.failure_at is not None and not context.checks.superseded(listing.failure_at):
                self._connection_error(listing.auth_error)
                return True
            return listing.cancelled.is_set()

        def deliver(outcome):
            if discard():
                return
            error, result = outcome
            # A refreshed tree or a different row supersedes presentation,
            # not fresh STS evidence about this still-live account.
            if listing.failure_at is not None:
                if change and result is not None and context.can_dispatch():
                    # A submitted command failed. Keep its error on the same
                    # target without disconnecting a newly verified account.
                    done(result)
                else:
                    on_error(_Superseded("Caller check superseded. Please retry."))
                return
            since = listing.requested_at if (ssm_target or change) else listing.initial_at
            if isinstance(error, _Superseded) or not context.can_dispatch(since):
                on_error(
                    _Superseded(
                        "Caller check superseded. Check AWS before repeating this action."
                        if change
                        else "Caller check superseded. Please retry."
                    )
                )
                return
            # An explicit result belongs to the caller and details request.
            # Only automatic describes and pagination belong to the listing.
            # Mutations also own follow-up work even after another row click.
            if not error and (change or (explicit and detail == self._details_request)):
                done(result)
                return
            if not current():
                if details and detail == self._details_request:
                    self._details.setPlainText(
                        "Action cancelled before launch. Review the target and confirm again."
                        if change
                        else "View refreshed. Select the resource again."
                    )
                return
            if ssm_target and error:
                self._ssm.pending.pop(ssm_target, None)
            if error:
                if isinstance(error, _PolicyChanged):
                    self._context = self._context.with_production(self._is_production())
                    self._show_identity()
                    self._details.setPlainText(str(error))
                else:
                    self._connection_error(str(error))
                return
            if ssm_target and (
                self._checking_identity or not context.permits_action(self._is_production())
            ):
                self._context = self._context.with_production(self._is_production())
                self._show_identity()
                self._ssm.pending.pop(ssm_target, None)
                self._ssm.report(ssm_target, "Review the account and reconnect.")
                return
            done(result)

        def on_error(exc):
            if not discard() and (
                current() or ((change or explicit) and detail == self._details_request)
            ):
                if ssm_target:
                    self._ssm.pending.pop(ssm_target, None)
                failed(exc)

        run_in_thread(guarded, deliver, on_error, owner=self, name=name)

    # ── Overview ────────────────────────────────────────────────────

    def _refresh(self, *, retrying: bool = False) -> None:
        if self._work.stopped.is_set() or self._active_login:
            return
        if not aws_cli.aws_available():
            self._replace_overview()
            self._connection_error("AWS CLI not installed")
            return
        if not self._profile and self._loaded_once:
            self._load_profiles()
            return
        if not self._recovery.isHidden():
            self._recovery.display(
                "Retrying connection…" if retrying else "Connecting…",
                "Verifying the selected AWS account.",
            )
        profile, region = self._profile, self._region
        self._replace_overview()
        request = self._overview_request
        binding = self._context
        listing = _Listing(
            profile,
            region,
            processes=self._work.overview,
            owner=binding if binding.authenticated else None,
        )
        self._checking_identity = True
        self._advisor_btn.setEnabled(False)
        self._loading_more.clear()
        self._pending = {rt.key for rt in RESOURCE_TYPES}
        self._status_label.setText("  Waiting for AWS STS…")

        def stale_initial() -> bool:
            # Check again on delivery. A newer read of the old account may
            # have completed while Qt was waiting to display a changed caller.
            return (
                binding.authenticated
                and listing.initial_at is not None
                and listing.discovery is not binding
                and binding.checks.superseded(listing.initial_at)
            )

        def part(key: str, section) -> None:
            checked_at = listing.checked_at
            checks = listing.discovery.checks if listing.discovery else None

            def show() -> None:
                if request != self._overview_request or stale_initial():
                    return
                if key == "identity" or checks is None or checks.permits(listing.initial_at):
                    self._on_part(key, section, checked_at=checked_at, checks=checks)
                    if key == "identity" and request == self._overview_request:
                        self._wait.stop()
                        self._status_label.setText("  Identity verified · loading services…")

            call_on_gui(show, owner=self)

        def done(data: dict) -> None:
            if request != self._overview_request:
                return
            checks = listing.discovery.checks if listing.discovery else binding.checks
            if (
                stale_initial()
                or (listing.failure_at is not None and checks.superseded(listing.failure_at))
                or (
                    listing.discovery
                    and data.get("identity")
                    and not checks.permits(listing.initial_at)
                )
            ):
                failed(_Superseded("Caller check superseded. Please refresh."))
                return
            self._advisor_btn.setEnabled(True)
            self._on_overview(data, checked_at=listing.checked_at)
            self._wait.stop()

        def failed(exc: Exception) -> None:
            if request == self._overview_request:
                self._wait.stop()
                self._checking_identity = False
                self._pending = set()
                self._advisor_btn.setEnabled(True)
                self._status_label.setText(f"  Error: {_safe_failure(exc)}")
                if self._identity is None or not self._recovery.isHidden():
                    self._connection_error("Connection failed")
                else:
                    self._populate_tree(final=False)  # no longer "Loading n more…"

        self._run_identity_check(
            listing,
            lambda: fetch_overview(profile, region, part, listing=listing),
            done,
            failed,
            test_only=False,
            retrying=retrying,
        )

    def _production_key(self) -> str:
        account = str((self._identity or {}).get("Account", ""))
        return f"aws/production/{account}" if re.fullmatch(r"[0-9]{12}", account) else ""

    def _is_production(self) -> bool:
        key = self._production_key()
        return bool(key and self._preferences.value(key, False, type=bool))

    def _update_connection_menu(self) -> None:
        sso, session = aws_cli.sso_target(self._profile)
        self._sso_action.setVisible(bool(sso))
        self._sso_action.setEnabled(not self._active_login and session not in self._signing_in)
        self._production_action.setData(self._production_key())
        self._production_action.setEnabled(bool(self._production_key()))
        self._production_action.setChecked(self._is_production())

    def _mark_production(self, marked: bool) -> None:
        key = self._production_key()
        if key and key == self._production_action.data():
            self._preferences.setValue(key, marked)
            self._context = self._context.with_production(marked)
            self._show_identity()

    def _show_identity(self) -> None:
        self._identity_label.setVisible(bool(self._identity))
        self._badge.setVisible(bool(self._identity))
        self._advisor_btn.setVisible(bool(self._identity and self._last_refresh))
        self._identity_label.setText(self._signed_in_as().replace(", signed in as ", " · "))
        production = self._is_production()
        if self._advisor:
            self._advisor.set_production(production)
        status = "PRODUCTION · Connected" if production else "Connected"
        self._badge.setText(
            status + (f" · Updated {self._last_refresh}" if self._last_refresh else "")
        )
        self._badge.setStyleSheet(
            f"font-size: {tc.FONT_XS}px; font-weight: 600; color: {tc.get('accent_warning' if production else 'text_link')};"
        )

    def _with_section(self, key: str, rows: list[dict], part: dict) -> dict:
        """The overview with one section replaced. A new dict: the one
        held may be the caller's own."""
        overview = dict(self._overview)
        overview[key] = rows
        for name, field in (("errors", "error"), ("notes", "note"), ("tokens", "token")):
            kept = dict(overview.get(name) or {})
            if part.get(field):
                kept[key] = part[field]
            else:
                kept.pop(key, None)
            overview[name] = kept
        return overview

    def _on_part(
        self, key: str, part, *, checked_at: int | None = None, checks: CallerChecks | None = None
    ) -> None:
        """One piece of the refresh under way has arrived."""
        if key == "identity":
            self._show_recovery(False)
            self._set_identity(part, checked_at=checked_at, checks=checks)
            return
        self._pending.discard(key)
        self._overview = self._with_section(key, list(part.get("rows") or []), part)
        self._populate_tree(final=False)
        total = len(RESOURCE_TYPES)
        self._status_label.setText(
            f"  {self._profile or 'default'} @ {self._region} — loading… "
            f"({total - len(self._pending)} of {total} services)"
        )

    def _on_overview(self, data: dict, *, checked_at: int | None = None) -> None:
        error = data.get("errors", {}).get("identity")
        if error or not valid_identity(data.get("identity")):
            self._connection_error(error or "Invalid AWS caller identity")
            return
        self._set_identity(data["identity"], checked_at=checked_at)
        self._overview = data
        self._pending = set()
        errors: dict = data.get("errors", {})
        self._populate_tree()

        self._show_recovery(False)
        self._last_refresh = datetime.now().strftime("%H:%M:%S")
        self._show_identity()
        found = [(rt.title, len(data.get(rt.key, []))) for rt in RESOURCE_TYPES]
        total = sum(n for _, n in found)
        services = sum(1 for _, n in found if n)
        counts = f"{total} resources in {services} services" if total else "no resources"
        problems = [f"{k}: {v}" for k, v in errors.items()]
        suffix = f"  ({'; '.join(problems)})" if problems else ""
        self._status_label.setText(
            f"  {self._profile or 'default'} @ {self._region} — {counts}{suffix}"
        )

    def _show_hint(self, text: str) -> None:
        self._tree.clear()
        self._no_matches.hide()
        self._empty_note.setText("")
        self._empty_note.setVisible(False)
        hint = QTreeWidgetItem(self._tree)
        hint.setText(0, text)
        hint.setForeground(0, QColor(tc.get("text_muted")))
        hint.setFlags(Qt.ItemFlag.NoItemFlags)
        hint.setFirstColumnSpanned(True)

    @staticmethod
    def _section_text(title: str, count: int, expanded: bool, more: bool = False) -> str:
        return f"{'▾' if expanded else '▸'}  {title} ({count}{'+' if more else ''})"

    def _populate_tree(self, final: bool = True) -> None:
        """Rebuild the tree from ``self._overview``.

        ``final`` is False while a refresh is still arriving section by
        section: the rows are shown, and what depends on the whole
        listing (re-reading the details, "no longer listed") waits.
        """
        if self._active_menu is not None:
            self._populate_deferred = final or bool(self._populate_deferred)
            return
        # A rebuild drops the selection and jumps to the top. A refresh
        # now rebuilds once per service, so both have to survive it.
        current = self._tree.currentItem()
        selected = current.data(0, Qt.ItemDataRole.UserRole) if current else None
        selecting = self._select_timer.isActive()
        self._scroll_to = self._tree.verticalScrollBar().value()

        self._tree.clear()
        data = self._overview
        errors: dict = data.get("errors", {})
        notes: dict = data.get("notes", {})
        tokens: dict = data.get("tokens", {})
        bold = QFont()
        bold.setBold(True)
        empty: list[str] = []

        for rt in RESOURCE_TYPES:
            rows = data.get(rt.key, [])
            if not rows and rt.key not in errors:
                if rt.key not in self._pending:  # not "none" until it has answered
                    empty.append(rt.title)
                continue
            expanded = rt.key not in self._collapsed
            token = tokens.get(rt.key)
            more = rt.key in notes or bool(token)
            root = QTreeWidgetItem(self._tree)
            root.setText(0, self._section_text(rt.title, len(rows), expanded, more))
            root.setFont(0, bold)
            root.setFirstColumnSpanned(True)
            root.setData(
                0, Qt.ItemDataRole.UserRole, {"section": rt.key, "title": rt.title, "more": more}
            )
            if rt.key in errors:
                err = QTreeWidgetItem(root)
                err.setText(0, errors[rt.key])
                err.setToolTip(0, errors[rt.key])
                err.setForeground(0, QColor(tc.get("accent_warning")))
                err.setFlags(Qt.ItemFlag.NoItemFlags)
                err.setFirstColumnSpanned(True)
            for row in rows:
                item = QTreeWidgetItem(root)
                item.setText(0, row.get("label", row.get("name", "")))
                item.setText(1, str(row.get("status") or ""))
                item.setText(2, str(row.get("info") or ""))
                item.setToolTip(0, row.get("label", ""))
                colour = rt.status_colour(row)
                if colour:
                    item.setForeground(1, QColor(tc.get(colour)))
                item.setData(0, Qt.ItemDataRole.UserRole, {"type": rt.key, **row})
            if token:
                # The listing stopped at its limit and can be continued.
                cut = QTreeWidgetItem(root)
                loading = (self._overview_request, rt.key) in self._loading_more
                cut.setText(
                    0,
                    "Loading more…"
                    if loading
                    else f"Load more…  (the first {len(rows)} are shown)",
                )
                cut.setForeground(0, QColor(tc.get("text_muted" if loading else "text_link")))
                cut.setToolTip(0, notes.get(rt.key, ""))
                cut.setFirstColumnSpanned(True)
                cut.setData(0, Qt.ItemDataRole.UserRole, {"more_of": rt.key, "label": cut.text(0)})
            elif more:
                # The listing was cut short: say so, or it reads as complete.
                cut = QTreeWidgetItem(root)
                cut.setText(0, notes[rt.key])
                cut.setForeground(0, QColor(tc.get("text_muted")))
                cut.setFlags(Qt.ItemFlag.NoItemFlags)
                cut.setFirstColumnSpanned(True)
            # Expand only after the children exist.
            root.setExpanded(expanded)

        listed = self._tree.topLevelItemCount()
        self._empty_note.setText("None here: " + ", ".join(empty) if empty and listed else "")
        if self._pending and not final:
            waiting = QTreeWidgetItem(self._tree)
            still = len(self._pending)
            waiting.setText(
                0,
                f"Loading {still} more service{'' if still == 1 else 's'}…"
                if listed
                else "Loading…",
            )
            waiting.setForeground(0, QColor(tc.get("text_muted")))
            waiting.setFlags(Qt.ItemFlag.NoItemFlags)
            waiting.setFirstColumnSpanned(True)
        elif not listed:
            hint = QTreeWidgetItem(self._tree)
            hint.setText(0, "Nothing found in this region for this profile.")
            hint.setForeground(0, QColor(tc.get("text_muted")))
            hint.setFlags(Qt.ItemFlag.NoItemFlags)
            hint.setFirstColumnSpanned(True)
        self._update_group_counts()
        self._apply_filter(self._filter.text())
        self._restore_details_row(final)

        if selecting and isinstance(selected, dict) and "type" in selected:
            # A row was clicked a moment ago and its details not yet asked
            # for: the rebuild must not swallow the click.
            item = self._find_item(selected["type"], selected.get("id", ""))
            if item is not None:
                self._tree.blockSignals(True)
                self._tree.setCurrentItem(item)
                self._tree.blockSignals(False)
                self._select_timer.start(self._SELECT_DEBOUNCE_MS)
        bar = self._tree.verticalScrollBar()
        bar.setValue(self._scroll_to)
        if bar.value() != self._scroll_to:
            # The rows are laid out later; until then there is nowhere to scroll to.
            QTimer.singleShot(0, self._restore_scroll)

    def _update_group_counts(self) -> None:
        for index in range(self._group.count()):
            group = self._group.itemData(index)
            keys = _GROUPS[group] if group else BY_KEY
            count = sum(len(self._overview.get(key, [])) for key in keys)
            self._group.setItemText(index, f"{group or 'All resources'} ({count})")

    def _restore_scroll(self) -> None:
        self._tree.verticalScrollBar().setValue(self._scroll_to)

    def _find_item(self, kind: str, ident: str):
        for i in range(self._tree.topLevelItemCount()):
            section = self._tree.topLevelItem(i)
            for j in range(section.childCount()):
                data = section.child(j).data(0, Qt.ItemDataRole.UserRole)
                if isinstance(data, dict) and data.get("type") == kind and data.get("id") == ident:
                    return section.child(j)
        return None

    def _restore_details_row(self, final: bool = True) -> None:
        """After a refresh: re-select the row the details are about, or say it has gone.

        Rebuilding the tree drops the selection, and the details pane used
        to keep showing a resource that was no longer in the list (a
        database that had finished deleting) as if it were current.

        Part-way through a refresh (``final`` False) the row is only
        selected again: whether it has gone, and what it now says, is
        settled once, when everything has arrived.
        """
        row = self._details_row
        if row is None:
            return
        item = self._find_item(row.get("type", ""), row.get("id", ""))
        if not final:
            if item is not None:
                self._tree.blockSignals(True)
                self._tree.setCurrentItem(item)
                self._tree.blockSignals(False)
            return
        if item is None:
            self._details_row = None
            self._details_is_describe = False
            self._console_btn.setEnabled(False)
            title = self._details_title.text()
            if not title.endswith(_GONE_SUFFIX):
                self._details_title.setText(title + _GONE_SUFFIX)
            return
        self._tree.blockSignals(True)  # selecting must not count as a click
        self._tree.setCurrentItem(item)
        self._tree.blockSignals(False)
        self._details_row = item.data(0, Qt.ItemDataRole.UserRole)
        if self._details_is_describe:
            # Bring the details up to date with the refreshed row; an
            # action result or a log tail is left alone.
            self._on_item_selected(item, None, keep_text=True)

    def _on_item_clicked(self, item, _column: int) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(data, dict) and "section" in data:
            item.setExpanded(not item.isExpanded())
        elif isinstance(data, dict) and "more_of" in data:
            self._load_more(data["more_of"])

    def _load_more(self, key: str) -> None:
        """Fetch the next page of a listing that stopped at its limit."""
        token = (self._overview.get("tokens") or {}).get(key)
        request = self._overview_request
        if not token or (request, key) in self._loading_more:
            return
        title = BY_KEY[key].title
        if self._pending:
            # The refresh under way ends by putting its own listing in
            # place, which would take the extra rows away again.
            self._status_label.setText(
                f"  Still refreshing — load more {title} when it has finished"
            )
            return
        profile, region = self._profile, self._region
        self._loading_more.add((request, key))
        self._populate_tree(final=False)

        def done(part: dict) -> None:
            self._loading_more.discard((request, key))
            by_id = {row["id"]: row for row in self._overview.get(key, [])}
            for row in part.get("rows") or []:
                by_id.setdefault(row["id"], row)
            merged = list(by_id.values())
            sort_rows(key, merged)
            error = part.get("error", "")
            if error:
                # Keep the token: the same page can be asked for again.
                part = dict(part, error="", token=token)
            self._overview = self._with_section(key, merged, part)
            self._populate_tree(final=False)
            self._status_label.setText(
                f"  Couldn't load more {title}: {error}"
                if error
                else f"  {title}: {len(merged)} shown"
                + ("" if part.get("token") else " — that is all of them")
            )

        def failed(exc: Exception) -> None:
            self._loading_more.discard((request, key))
            self._populate_tree(final=False)
            self._status_label.setText(f"  Couldn't load more {title}: {_safe_failure(exc)}")

        self._run_connected(
            lambda listing: fetch_more(profile, region, key, token, listing=listing),
            done,
            failed,
            name="aws-more",
        )

    def _on_section_toggled(self, item, expanded: bool) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not (isinstance(data, dict) and "section" in data):
            return
        key = data["section"]
        if not self._filtering:
            if expanded:
                self._collapsed.discard(key)
            else:
                self._collapsed.add(key)
        count = sum(
            1
            for i in range(item.childCount())
            if "type" in (item.child(i).data(0, Qt.ItemDataRole.UserRole) or {})
        )
        item.setText(0, self._section_text(data["title"], count, expanded, data.get("more", False)))

    def _apply_filter(self, text: str) -> None:
        """Hide resources whose name/info don't contain ``text``."""
        needle = text.strip().lower()
        # Not while filtering: "None here" is about the account, not the filter.
        group = self._group.currentData()
        self._empty_note.setVisible(bool(self._empty_note.text()) and not needle and not group)
        restoring = self._filtering and not needle
        self._filtering = bool(needle)
        for i in range(self._tree.topLevelItemCount()):
            section = self._tree.topLevelItem(i)
            meta = section.data(0, Qt.ItemDataRole.UserRole)
            if not (isinstance(meta, dict) and "section" in meta):
                section.setHidden(bool(needle))
                continue
            key = meta["section"]
            if restoring:
                section.setExpanded(key not in self._collapsed)
            visible = 0
            for j in range(section.childCount()):
                child = section.child(j)
                hay = f"{child.text(0)} {child.text(1)} {child.text(2)}".lower()
                data = child.data(0, Qt.ItemDataRole.UserRole)
                hay += f" {meta['title']} {key} {(data or {}).get('id', '')}".lower()
                more = isinstance(data, dict) and "more_of" in data
                if more:
                    # The continuation is last. Keep it reachable even if
                    # the only match is on a page we haven't fetched yet.
                    label = data["label"]
                    if (
                        needle
                        and not visible
                        and (self._overview_request, meta["section"]) not in self._loading_more
                    ):
                        label = "Load more…  (no matches on loaded pages)"
                    child.setText(0, label)
                show = more or not needle or needle in hay
                child.setHidden(not show)
                visible += show
            section.setHidden(
                bool(group and key not in _GROUPS[group]) or bool(needle and visible == 0)
            )
            if needle and visible:
                section.setExpanded(True)
        self._no_matches.setVisible(
            bool(group or needle)
            and not self._pending
            and not any(
                not self._tree.topLevelItem(i).isHidden()
                for i in range(self._tree.topLevelItemCount())
            )
        )

    # ── Details ─────────────────────────────────────────────────────

    def _bind_details(self, target: tuple[str, str] | None) -> None:
        """An explicit result supersedes even a selection still being debounced."""
        self._select_timer.stop()
        item = self._find_item(*target) if target else None
        row = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        self._details_row = row
        resource = BY_KEY.get(row["type"]) if row else None
        self._console_btn.setEnabled(resource is not None and resource.console_url is not None)

    def _show_in_details(
        self,
        title: str,
        argv: list[str],
        *,
        target: tuple[str, str] | None = None,
        json_output: bool = True,
        summarize=None,
        describe: bool = False,
        keep_text: bool = False,
        after=None,
        change: bool = False,
        facts=None,
        output_label: str = "Full output",
    ) -> None:
        """Run ``argv`` and show its output in the details pane.

        ``describe`` marks the output as the selected row's own details
        (re-fetched on refresh). ``keep_text`` leaves the current text up
        while reloading. ``after`` runs once the command has succeeded.
        ``facts(run)`` makes further calls for the summary; it runs
        alongside ``argv`` and its rows follow the summary's.
        """
        self._bind_details(target)
        self._details_title.setText(title)
        if not keep_text:
            self._details.setPlainText("Loading...")
        self._details_is_describe = describe
        self._details_request += 1
        request = self._details_request
        profile, region = self._profile, self._region
        self._details_context = (profile, region)

        def work(launch):
            from concurrent.futures import ThreadPoolExecutor

            def run(extra_argv: list[str]) -> tuple[str, int]:
                return launch(extra_argv, profile=profile, region=region, timeout=30)

            with ThreadPoolExecutor(max_workers=2) as pool:
                extra = pool.submit(facts, run) if facts is not None else None
                main = launch(
                    argv, profile=profile, region=region, timeout=60, json_output=json_output
                )
                try:
                    pairs = extra.result() if extra is not None else []
                except Exception:  # the summary is a bonus; never lose the output to it
                    logger.exception("AWS details: extra facts failed")
                    pairs = []
            return main, pairs

        def done(result):
            (output, code), pairs = result
            if code == 0 and after is not None:
                # The action happened even if the pane has since moved on
                # to another resource, so this must not depend on it.
                after()
            if request != self._details_request:
                return
            text = _pretty(output) if code == 0 else output
            if code == 0 and summarize is not None:
                try:
                    pairs = [*summarize(json.loads(output)), *pairs]
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass
            # The facts stand on their own calls, so they show even when
            # the main one failed (a bucket you can't list still has them).
            summary = format_summary(pairs)
            if summary:
                text = f"{summary}\n\n── {output_label} ──\n{text}"
            self._current_details_text = text
            self._details.setPlainText(text or "(no output)")

        def failed(exc: Exception) -> None:
            if request == self._details_request:
                self._details.setPlainText(f"Error: {_safe_failure(exc)}")

        self._run_connected(
            work,
            done,
            failed,
            change=change,
            details=True,
            explicit=not describe,
            name="aws-details",
        )

    def _on_current_item_changed(self, current, previous) -> None:
        """The selection moved: fetch its details once it has settled."""
        if current is None:
            self._select_timer.stop()
        elif self._SELECT_DEBOUNCE_MS:
            self._select_timer.start(self._SELECT_DEBOUNCE_MS)
        else:
            self._on_item_selected(current, previous)

    def _describe_current(self) -> None:
        # Whatever is current now — the item that started the timer may
        # have been replaced by a refresh since.
        self._on_item_selected(self._tree.currentItem(), None)

    def _on_item_selected(self, current, previous, *, keep_text: bool = False) -> None:
        if not current:
            return
        data = current.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict) or "type" not in data:
            return
        rt = BY_KEY.get(data["type"])
        if rt is None or rt.describe is None:
            return
        self._show_in_details(
            f"{rt.heading or rt.title.split()[0].upper()} — "
            f"{data.get('name') or data.get('id', '')}",
            rt.describe(data),
            target=(data["type"], data["id"]),
            json_output=not rt.describe_is_text,
            summarize=rt.summarize,
            describe=True,
            keep_text=keep_text,
            facts=(lambda run: rt.facts(data, run)) if rt.facts is not None else None,
            output_label=rt.output_label,
        )

    def _console_url(self, row: dict | None) -> str:
        if not row:
            return ""
        rt = BY_KEY.get(row.get("type", ""))
        if rt is None or rt.console_url is None:
            return ""
        return rt.console_url(row, self._region or "us-east-1")

    def _open_console(self, row: dict | None) -> None:
        url = self._console_url(row)
        if not url:
            return
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl(url))
        self._status_label.setText(
            f"  Opened {row.get('name') or row.get('id')} in the AWS Console"
        )

    # ── Connect to instances (terminal) ─────────────────────────────

    @staticmethod
    def ssh_target_for(instance: dict):
        """Seed for the SSH dialog: the instance's address, default EC2 user."""
        from polyglot_ai.core.ssh import SshTarget

        return SshTarget(host=instance.get("ip", ""), user="ec2-user")

    def ssm_command_for(self, instance_id: str) -> str:
        from polyglot_ai.core.ssh import ssm_command

        return ssm_command(instance_id, profile=self._profile, region=self._region)

    def _connect_ssh(self, instance: dict) -> None:
        window = self.window()
        opener = getattr(window, "open_ssh_session", None)
        if opener is not None:
            opener(self.ssh_target_for(instance))

    def _connect_ssm(self, instance_id: str) -> None:
        if self._work.stopped.is_set():
            return
        if self._checking_identity or not self._context.can_dispatch():
            self._status_label.setText("  Verify the account before starting a session.")
            return
        if not self._ssm.reserve(instance_id):
            return
        self._run_connected(
            None,
            lambda runtime: self._start_ssm(instance_id, runtime),
            lambda exc: self._ssm.report(instance_id, "Could not verify the session target."),
            name="aws-ssm",
            ssm_target=instance_id,
        )

    def _start_ssm(self, instance_id: str, runtime: aws_cli.CliRuntime) -> None:
        self._ssm.launch(instance_id, self._context, runtime)

    # ── Connect to databases (Database panel) ───────────────────────

    #: RDS engines that have their own entry in the dialog's type list.
    _ENGINE_LABELS = {
        "mariadb": "MariaDB",
        "aurora-postgresql": "Amazon Aurora (PostgreSQL)",
        "aurora-mysql": "Amazon Aurora (MySQL)",
    }

    @staticmethod
    def _database_unsupported_reason(db: dict) -> str:
        if not db.get("endpoint"):
            return "This instance has no endpoint yet (it may still be creating)."
        return f"The Database panel has no driver for the “{db.get('engine', '?')}” engine."

    def database_prefill_for(self, db: dict) -> dict | None:
        """Fields for the Database panel's connection dialog, from an RDS row.

        None when the engine isn't one the panel can talk to (Db2) or the
        instance has no endpoint. The password is never known here.
        """
        from polyglot_ai.core.db_dialects import db_type_for_rds_engine

        db_type = db_type_for_rds_engine(db.get("engine", ""))
        if db_type is None or not db.get("endpoint"):
            return None
        prefill = {
            "name": db.get("id", ""),
            "db_type": db_type,
            "engine_label": self._ENGINE_LABELS.get(db.get("engine", "").lower()),
            "host": db["endpoint"],
            "port": db.get("port") or "",
            "user": db.get("master_user", ""),
            "database": db.get("db_name", ""),
            # RDS supports TLS on every engine; several require it.
            "ssl": "require",
            "profile": self._profile,
            "region": self._region,
        }
        if not db.get("public"):
            # Only machines inside the VPC can reach it. Offer Session
            # Manager through one of the running instances listed here.
            prefill["route"] = "ssm"
            prefill["bastions"] = [
                (f"{row['id']}  {row.get('name', '')}".strip(), row["id"])
                for row in self._overview.get("ec2", [])
                if row.get("state") == "running"
            ]
            prefill["note"] = (
                "This instance isn't publicly accessible, so it is reached through "
                "a machine in its network."
            )
        return prefill

    def _connect_database(self, db: dict) -> None:
        prefill = self.database_prefill_for(db)
        if prefill is None:
            self._status_label.setText(f"  {self._database_unsupported_reason(db)}")
            return
        window = self.window()
        panel = getattr(window, "database_panel", None)
        if panel is None or not hasattr(panel, "new_connection_from"):
            return
        switch = getattr(window, "_on_activity_changed", None)
        if switch is not None:
            switch("database")
        panel.new_connection_from(prefill)

    # ── Context menu ────────────────────────────────────────────────

    def _show_context_menu(self, pos) -> None:
        item = self._tree.itemAt(pos)
        if not item:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict) or "type" not in data:
            return  # section headers and notes have no menu
        kind = data["type"]

        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background: {tc.get('bg_surface')}; color: {tc.get('text_primary')}; "
            f"border: 1px solid {tc.get('border_card')}; font-size: {tc.FONT_SM}px; }}"
            f"QMenu::item {{ padding: 4px 20px; }}"
            f"QMenu::item:selected {{ background: {tc.get('bg_active')}; }}"
        )

        if kind == "lambda":
            name = data["name"]
            menu.addAction("Tail logs (last hour)").triggered.connect(
                lambda: self._tail_lambda_logs(data)
            )
            menu.addAction("Configuration").triggered.connect(
                lambda: self._on_item_selected(item, None)
            )
            menu.addSeparator()
            menu.addAction("Invoke…").triggered.connect(lambda: self._invoke_lambda(name))
        elif kind == "ec2":
            iid = data["id"]
            menu.addAction("Describe").triggered.connect(lambda: self._on_item_selected(item, None))
            menu.addSeparator()
            if data["state"] == "running":
                if data.get("ip"):
                    menu.addAction("Connect via SSH…").triggered.connect(
                        lambda: self._connect_ssh(data)
                    )
                menu.addAction("Connect via Session Manager (SSM)").triggered.connect(
                    lambda: self._connect_ssm(iid)
                )
                menu.addSeparator()
                menu.addAction("Stop instance…").triggered.connect(
                    lambda: self._ec2_action("stop-instances", iid, "Stop")
                )
                menu.addAction("Reboot instance…").triggered.connect(
                    lambda: self._ec2_action("reboot-instances", iid, "Reboot")
                )
            elif data["state"] == "stopped":
                menu.addAction("Start instance…").triggered.connect(
                    lambda: self._ec2_action("start-instances", iid, "Start")
                )
        elif kind == "ecs":
            cluster, name = data["cluster"], data["name"]
            menu.addAction("Describe").triggered.connect(lambda: self._on_item_selected(item, None))
            menu.addAction("Recent events").triggered.connect(
                lambda: self._show_in_details(
                    f"EVENTS — {name}",
                    [
                        "ecs",
                        "describe-services",
                        "--cluster",
                        cluster,
                        "--services",
                        name,
                        "--query",
                        "services[0].events[:20]",
                    ],
                    target=(kind, data["id"]),
                )
            )
            menu.addAction("Running tasks").triggered.connect(
                lambda: self._show_in_details(
                    f"TASKS — {name}",
                    [
                        "ecs",
                        "list-tasks",
                        "--cluster",
                        cluster,
                        "--service-name",
                        name,
                        "--desired-status",
                        "RUNNING",
                    ],
                    target=(kind, data["id"]),
                )
            )
            menu.addSeparator()
            menu.addAction("Force new deployment…").triggered.connect(
                lambda: self._ecs_redeploy(cluster, name)
            )
        elif kind == "eks":
            cluster = data["name"]
            menu.addAction("Describe").triggered.connect(lambda: self._on_item_selected(item, None))
            menu.addAction("Node groups").triggered.connect(
                lambda: self._show_in_details(
                    f"NODE GROUPS — {cluster}",
                    ["eks", "list-nodegroups", "--cluster-name", cluster],
                    target=(kind, data["id"]),
                )
            )
            menu.addSeparator()
            menu.addAction("Add to kubeconfig…").triggered.connect(
                lambda: self._eks_update_kubeconfig(cluster)
            )
        elif kind == "rds":
            menu.addAction("Describe").triggered.connect(lambda: self._on_item_selected(item, None))
            connect = menu.addAction("Connect in Database panel…")
            if self.database_prefill_for(data) is None:
                connect.setEnabled(False)
                connect.setToolTip(self._database_unsupported_reason(data))
            connect.triggered.connect(lambda: self._connect_database(data))
            menu.addSeparator()
            menu.addAction("Snapshots").triggered.connect(lambda: self._rds_snapshots(data))
            menu.addAction("Create snapshot…").triggered.connect(lambda: self._rds_snapshot(data))
        elif kind == "elb":
            menu.addAction("Describe").triggered.connect(lambda: self._on_item_selected(item, None))
            if data.get("dns"):
                menu.addAction("Copy DNS name").triggered.connect(
                    lambda: self._copy_text(data["dns"])
                )
        elif kind == "ecr":
            menu.addAction("Describe").triggered.connect(lambda: self._on_item_selected(item, None))
            menu.addAction("Copy repository URI").triggered.connect(
                lambda: self._copy_text(data["uri"])
            )
            menu.addAction("Copy docker login command").triggered.connect(
                lambda: self._copy_text(
                    ecr_login_command(data, profile=self._profile, region=self._region)
                )
            )
        elif kind == "s3":
            bucket = data["name"]
            menu.addAction("List top-level objects").triggered.connect(
                lambda: self._on_item_selected(item, None)
            )
            menu.addAction("Copy s3:// URI").triggered.connect(
                lambda: self._copy_text(f"s3://{bucket}")
            )

        menu.addSeparator()
        if self._console_url(data):
            menu.addAction("Open in AWS Console").triggered.connect(
                lambda: self._open_console(data)
            )
        ident = data.get("arn") or data.get("url") or data.get("id") or data.get("name", "")
        if ident:
            what = "ARN" if data.get("arn") else "URL" if data.get("url") else "ID"
            menu.addAction(f"Copy {what}").triggered.connect(lambda: self._copy_text(ident))
        menu.addAction("Send details to AI").triggered.connect(self._send_details_to_ai)
        # The menu's actions hold this row. A refresh arriving while it
        # is open would delete the row from under them.
        self._active_menu = menu
        try:
            menu.exec(self._tree.viewport().mapToGlobal(pos))
        finally:
            self._active_menu = None
            deferred, self._populate_deferred = self._populate_deferred, None
            if deferred is not None:
                self._populate_tree(final=deferred)

    # ── Actions ─────────────────────────────────────────────────────

    def _signed_in_as(self) -> str:
        """``Account 123456789012, signed in as role Admin`` — "" until known."""
        identity = self._identity or {}
        account, arn = identity.get("Account", ""), identity.get("Arn", "")
        if not account:
            return ""
        kind, _, name = arn.rpartition(":")[2].partition("/")
        if kind == "assumed-role":
            who = f"role {name.split('/')[0]}"
        elif kind and name:
            who = f"{kind} {name.rsplit('/', 1)[-1]}"
        else:
            who = kind  # "root"
        return f"Account {account}" + (f", signed in as {who}" if who else "")

    def _confirm(self, title: str, text: str) -> bool:
        # A profile name is whatever the user called it; the account and
        # role are what the action will really run as.
        if self._checking_identity or not self._context.can_dispatch():
            self._status_label.setText("  Verify the account before confirming changes.")
            return False
        who = self._signed_in_as()
        if who:
            text = f"{text}\n\n{who}."
        self._context = self._context.with_production(self._is_production())
        confirmed = self._context
        if confirmed.production:
            title = f"Production · {title}"
            text = f"PRODUCTION ACCOUNT — verify the target before continuing.\n\n{text}"
        return (
            self._ask(title, text)
            and not self._checking_identity
            and confirmed.permits_action(self._is_production())
        )

    def _ask(self, title: str, text: str) -> bool:
        reply = QMessageBox.question(
            self,
            title,
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _where(self) -> str:
        """``eu-west-1 (profile work)`` — for confirmation dialogs."""
        return f"{self._region} (profile {self._profile or 'default'})"

    def _refresh_after_action(self) -> None:
        """An action changed something: the tree shows the state from before it."""
        self._refresh()
        if self._FOLLOW_UP_REFRESH_MS:
            # Stopping, starting and redeploying take a while. One later
            # look shows the settled state without making the panel poll.
            self._follow_up_request = self._overview_request
            self._follow_up_timer.start(self._FOLLOW_UP_REFRESH_MS)

    def _follow_up_refresh(self) -> None:
        # Skip it if anything refreshed (or the profile/region changed) since.
        if self._follow_up_request == self._overview_request:
            self._refresh()

    def _ec2_action(self, verb: str, instance_id: str, label: str) -> None:
        if not self._confirm(
            f"{label} instance",
            f"{label} EC2 instance {instance_id} in {self._where()}?\n\n"
            f"This runs: aws ec2 {verb} --instance-ids {instance_id}",
        ):
            return
        self._show_in_details(
            f"{label.upper()} — {instance_id}",
            ["ec2", verb, "--instance-ids", instance_id],
            target=("ec2", instance_id),
            change=True,
            after=self._refresh_after_action,
        )

    def _ecs_redeploy(self, cluster: str, service: str) -> None:
        if not self._confirm(
            "Force new deployment",
            f"Force a new deployment of {service} in cluster {cluster}, {self._where()}?\n\n"
            "Running tasks are replaced with fresh ones using the current task definition.",
        ):
            return
        self._show_in_details(
            f"REDEPLOY — {service}",
            [
                "ecs",
                "update-service",
                "--cluster",
                cluster,
                "--service",
                service,
                "--force-new-deployment",
                "--query",
                "service.deployments",
            ],
            target=("ecs", f"{cluster}/{service}"),
            change=True,
            after=self._refresh_after_action,
        )

    def _rds_snapshots(self, db: dict) -> None:
        self._show_in_details(
            f"SNAPSHOTS — {db.get('cluster') or db['id']}",
            list_snapshots_command(db),
            target=("rds", db["id"]),
        )

    def _rds_snapshot(self, db: dict) -> None:
        """Take a manual snapshot: AWS's own backup of the whole instance."""
        cluster = db.get("cluster", "")
        what = f"cluster {cluster} (which {db['id']} belongs to)" if cluster else db["id"]
        epoch = self._context.generation
        name, ok = QInputDialog.getText(
            self,
            "Create snapshot",
            f"Name for the snapshot of {what}:",
            text=default_snapshot_name(db),
        )
        if not ok or epoch != self._context.generation:
            return
        name = name.strip()
        problem = snapshot_name_problem(name, db)
        if problem:
            QMessageBox.warning(self, "Snapshot name", problem)
            return
        argv = snapshot_command(db, name)
        if not self._confirm(
            "Create snapshot",
            f"Create snapshot {name} of RDS {what} in {self._where()}?\n\n"
            "A manual snapshot is kept, and billed as backup storage, until you delete "
            "it. On a Single-AZ instance, reads and writes can pause for a moment while "
            "it starts.\n\n"
            f"This runs: aws {' '.join(argv)}",
        ):
            return
        self._show_in_details(
            f"SNAPSHOT — {cluster or db['id']}",
            argv,
            target=("rds", db["id"]),
            change=True,
            after=self._refresh_after_action,
        )

    def _eks_update_kubeconfig(self, cluster: str) -> None:
        """Write the cluster into ~/.kube/config so the Kubernetes panel can use it.

        Local change only (no AWS resources are modified), but it edits the
        user's kubeconfig and switches the current context, so ask first.
        """
        if not self._confirm(
            "Add to kubeconfig",
            f"Add EKS cluster {cluster} ({self._region}) to ~/.kube/config and make it "
            f"the current context?\n\nThis runs: aws eks update-kubeconfig --name {cluster}",
        ):
            return
        # Said only once the command has succeeded; a failure shows in the details.
        self._show_in_details(
            f"KUBECONFIG — {cluster}",
            ["eks", "update-kubeconfig", "--name", cluster],
            target=("eks", cluster),
            json_output=False,
            change=True,
            after=lambda: self._status_label.setText(
                f"  {cluster} added to kubeconfig — open the Kubernetes panel (Ctrl+Shift+8) to browse it"
            ),
        )

    def _tail_lambda_logs(self, function: dict) -> None:
        name = function["name"]
        # The function's configured group; /aws/lambda/<name> is only the default.
        log_group = function.get("log_group") or f"/aws/lambda/{name}"
        self._show_in_details(
            f"LOGS — {name}",
            ["logs", "tail", log_group, "--since", "1h", "--format", "short"],
            target=("lambda", name),
            json_output=False,
        )

    def _invoke_lambda(self, name: str) -> None:
        epoch = self._context.generation
        payload, ok = QInputDialog.getMultiLineText(
            self, "Invoke Lambda", f"JSON payload for {name}:", "{}"
        )
        if not ok or epoch != self._context.generation:
            return
        payload = payload.strip() or "{}"
        try:
            json.loads(payload)
        except json.JSONDecodeError as exc:
            QMessageBox.warning(self, "Invalid JSON", f"The payload isn't valid JSON:\n{exc}")
            return
        if not self._confirm(
            "Invoke Lambda", f"Invoke {name} in {self._where()} with that payload?"
        ):
            return
        self._bind_details(("lambda", name))
        self._details_title.setText(f"INVOKE — {name}")
        self._details.setPlainText("Invoking...")
        self._details_is_describe = False
        self._details_request += 1
        request = self._details_request
        profile, region = self._profile, self._region
        self._details_context = (profile, region)

        def work(launch):
            with tempfile.TemporaryDirectory() as tmp:
                payload_path = Path(tmp) / "payload.json"
                out_path = Path(tmp) / "response.json"
                payload_path.write_text(payload, encoding="utf-8")
                meta, code = launch(
                    [
                        "lambda",
                        "invoke",
                        "--function-name",
                        name,
                        "--cli-binary-format",
                        "raw-in-base64-out",
                        "--payload",
                        f"file://{payload_path}",
                        str(out_path),
                    ],
                    profile=profile,
                    region=region,
                    timeout=120,
                )
                body = (
                    out_path.read_text(encoding="utf-8", errors="replace")
                    if out_path.exists()
                    else ""
                )
            return meta, code, body

        def done(result):
            if request != self._details_request:
                return
            meta, code, body = result
            if code != 0:
                self._details.setPlainText(meta)
                return
            text = f"Response:\n{_pretty(body)}\n\nInvocation metadata:\n{_pretty(meta)}"
            self._current_details_text = text
            self._details.setPlainText(text)

        def failed(exc: Exception) -> None:
            # Like ``done``: by now the pane may be showing something else.
            if request == self._details_request:
                self._details.setPlainText(f"Error: {_safe_failure(exc)}")

        self._run_connected(work, done, failed, change=True, details=True, name="aws-lambda-invoke")

    def _copy_text(self, text: str) -> None:
        from PyQt6.QtWidgets import QApplication

        clipboard = QApplication.clipboard()
        if clipboard:
            clipboard.setText(text)
            self._status_label.setText(f"  Copied: {text}")

    def _details_for_ai(self) -> str:
        """The details pane as an AI provider may see it.

        The details can include secrets (Lambda environment values,
        response headers, stack outputs). They are shown here as the
        Console would show them, and withheld from anything sent on:
        the chat draft below and the AI's own reading of this panel.
        """
        return aws_redact.sanitize(self._details.toPlainText())

    def _send_details_to_ai(self) -> None:
        """Prefill the chat with the current details pane for explanation."""
        shown = self._details.toPlainText().strip()
        if not shown or shown in ("Loading...", "Invoking..."):
            return
        title = self._details_title.text()
        text = self._details_for_ai().strip()
        withheld = aws_redact.withheld(shown, text)
        # Cut after the secrets are out: half a JSON document can't be
        # read as one.
        if len(text) > 12_000:
            text = text[:12_000] + "\n... (truncated)"
        profile, region = self._details_context
        note = f"\n\n{aws_redact.NOTE}" if withheld else ""
        self._draft_chat(
            f"Here is AWS output ({title}, profile {profile or 'default'}, "
            f"region {region}). Explain what it shows, flag anything wrong, "
            f"and tell me what to do next:\n\n```\n{text}\n```{note}"
        )

    def _draft_chat(self, draft: str) -> None:
        window = self.window()
        chat = getattr(window, "chat_panel", None)
        if chat is None or not hasattr(chat, "prefill_input"):
            self._status_label.setText("  Chat unavailable")
            return
        chat.prefill_input(draft)
        right_tabs = getattr(window, "_right_tabs", None)
        if right_tabs is not None:
            idx = right_tabs.indexOf(chat)
            if idx >= 0:
                right_tabs.setCurrentIndex(idx)
            toggle = getattr(window, "_action_toggle_chat", None)
            if toggle is not None and not toggle.isChecked():
                toggle.setChecked(True)

    def _open_details_window(self) -> None:
        content = self._details.toPlainText()
        if not content or content == "Click a resource to view details":
            return
        from polyglot_ai.ui.panels.k8s_panel import _K8sDetailsWindow

        window = _K8sDetailsWindow(self._details_title.text(), content, self)
        window.setObjectName("awsDetailsWindow")
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        # A detached snapshot is not the current selection. Keep it local,
        # and apply the same redaction if its viewer is ever read directly.
        window.setProperty("excludeFromPanelRead", True)
        for viewer in window.findChildren(QPlainTextEdit):
            viewer.ai_text = lambda view=viewer: aws_redact.sanitize(view.toPlainText())
        window.show()
