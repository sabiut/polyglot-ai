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
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from polyglot_ai.core import aws_cli, aws_redact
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


class _Listing:
    """What the listings found, and the ``call`` each fetcher makes them with."""

    def __init__(self, profile: str, region: str) -> None:
        import threading

        self.profile, self.region = profile, region
        self.result: dict = {"identity": None, "errors": {}, "notes": {}, "tokens": {}}
        self.lock = threading.Lock()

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

        def call(argv: list[str], *, global_call: bool = False, report=fail):
            capped = "--max-items" in argv
            if capped and token:
                argv = [*argv, "--starting-token", token]
            out, code = aws_cli.run(
                argv, profile=self.profile, region="" if global_call else self.region
            )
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


def fetch_overview(profile: str, region: str, on_part=None) -> dict:
    """Identity, then every resource type in ``RESOURCE_TYPES``. Runs off-thread.

    Each section fails independently (one missing permission must not
    blank the panel); errors come back per section. The lists run in
    parallel — each is a separate CLI process that takes about a second.

    ``on_part(key, part)`` is told about each piece as it arrives, on
    this thread: ``"identity"`` with the identity, then every resource
    type, in the order they finish, with its rows, error, note and the
    token to continue it with. A slow service then holds up only itself.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    listing = _Listing(profile, region)
    result = listing.result
    for rt in RESOURCE_TYPES:
        result[rt.key] = []

    ident = listing.caller("identity")(["sts", "get-caller-identity"], global_call=True)
    if not ident:
        # Without an identity nothing else will work — don't make a dozen
        # more calls that produce the same credentials error.
        return result
    result["identity"] = ident
    if on_part is not None:
        on_part("identity", ident)

    def run_type(rt):
        try:
            return rt.key, rt.fetch(listing.caller(rt.key))
        except Exception as exc:  # a parser surprise must not sink the rest
            logger.exception("AWS %s listing failed", rt.key)
            with listing.lock:
                result["errors"].setdefault(rt.key, f"Couldn't read the listing: {exc}")
            return rt.key, []

    with ThreadPoolExecutor(max_workers=6) as pool:
        for future in as_completed([pool.submit(run_type, rt) for rt in RESOURCE_TYPES]):
            key, rows = future.result()
            for row in rows:
                row["type"] = key
            result[key] = rows
            if on_part is not None:
                on_part(key, listing.part(key, rows))
    return result


def fetch_more(profile: str, region: str, key: str, token: str) -> dict:
    """The next page of one section, from where ``token`` says the last stopped.

    Returns that section's part: ``rows`` (the new ones only), ``error``,
    ``note`` and the ``token`` for the page after, "" when this was the last.
    """
    listing = _Listing(profile, region)
    rows = BY_KEY[key].fetch(listing.caller(key, token))
    for row in rows:
        row["type"] = key
    return listing.part(key, rows)


class AwsPanel(QWidget):
    """AWS resource browser backed by the user's ``aws`` CLI."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._profile = ""
        self._region = ""
        self._identity: dict | None = None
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
        self._context_epoch = 0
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

        self._setup_ui()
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
        layout = QVBoxLayout(self)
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
        refresh_btn = make_icon_button(shared_icons.draw_refresh_icon(), "Refresh")
        refresh_btn.clicked.connect(self._refresh)
        h.addWidget(refresh_btn)
        layout.addWidget(self._header)

        self._selector_bar = QWidget()
        self._selector_bar.setObjectName("awsSelectorBar")
        sel = QVBoxLayout(self._selector_bar)
        sel.setContentsMargins(8, 4, 8, 4)
        sel.setSpacing(4)

        prof_row = QHBoxLayout()
        self._profile_label = QLabel("Profile:")
        self._profile_label.setFixedWidth(60)
        prof_row.addWidget(self._profile_label)
        self._profile_combo = QComboBox()
        self._profile_combo.currentTextChanged.connect(self._on_profile_changed)
        prof_row.addWidget(self._profile_combo, stretch=1)
        sel.addLayout(prof_row)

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
        sel.addLayout(region_row)

        self._identity_label = QLabel("")
        self._identity_label.setWordWrap(True)
        sel.addWidget(self._identity_label)

        from PyQt6.QtWidgets import QLineEdit

        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter resources…")
        self._filter.setClearButtonEnabled(True)
        self._filter.textChanged.connect(self._apply_filter)
        sel.addWidget(self._filter)
        layout.addWidget(self._selector_bar)

        self._splitter = QSplitter(Qt.Orientation.Vertical)

        self._tree = QTreeWidget()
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
        self._empty_note = QLabel("")
        self._empty_note.setWordWrap(True)
        self._empty_note.setVisible(False)
        listing = QWidget()
        listing_layout = QVBoxLayout(listing)
        listing_layout.setContentsMargins(0, 0, 0, 0)
        listing_layout.setSpacing(0)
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

        self._status_label = QLabel("  AWS: checking...")
        self._status_label.setFixedHeight(24)
        layout.addWidget(self._status_label)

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
        self._profile_combo.setStyleSheet(combo)
        self._region_combo.setStyleSheet(combo)
        label = f"color: {tc.get('text_muted')}; font-size: {tc.FONT_XS}px;"
        self._profile_label.setStyleSheet(label)
        self._region_label.setStyleSheet(label)
        self._identity_label.setStyleSheet(
            f"color: {tc.get('text_tertiary')}; font-size: {tc.FONT_XS}px; padding: 2px 0;"
        )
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
        self._status_label.setStyleSheet(
            f"font-size: {tc.FONT_XS}px; color: {tc.get('text_muted')}; "
            f"background: {tc.get('bg_surface')}; padding-left: 8px;"
        )

    # ── Profiles / regions ──────────────────────────────────────────

    def _load_profiles(self) -> None:
        if not aws_cli.aws_available():
            self._status_label.setText("  AWS CLI not installed")
            self._show_hint(
                "The AWS CLI (`aws`) isn't installed. Install it from "
                "https://aws.amazon.com/cli/ then run `aws configure`."
            )
            return

        def work():
            profiles = aws_cli.list_profiles()
            regions = {p: aws_cli.profile_region(p) for p in profiles}
            return profiles, regions

        def done(result):
            profiles, regions = result
            self._profile_combo.blockSignals(True)
            self._profile_combo.clear()
            self._profile_combo.addItems(profiles or ["default"])
            self._profile_combo.blockSignals(False)
            self._profile = self._profile_combo.currentText()
            region = regions.get(self._profile) or aws_cli.profile_region("") or "us-east-1"
            self._region_combo.blockSignals(True)
            self._region_combo.setCurrentText(region)
            self._region_combo.blockSignals(False)
            self._region = region
            self._publish_context()
            self._refresh()

        run_in_thread(work, done, owner=self, name="aws-profiles")

    def _on_profile_changed(self, text: str) -> None:
        if text and text != self._profile:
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
        self._overview_request += 1
        self._pending.clear()
        self._clear_resources()
        self._refresh()

    def _clear_resources(self) -> None:
        """Invalidate old resources without cancelling the incoming identity's refresh."""
        self._context_epoch += 1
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
        self._identity = None
        self._identity_label.setText("")
        self._show_hint("Loading…")

    def _set_identity(self, identity: dict | None) -> None:
        # Credentials can change under an unchanged profile, including
        # while Qt is processing events in a modal confirmation dialog.
        if self._identity and self._identity.get("Account") != (identity or {}).get("Account"):
            self._clear_resources()
        self._identity = identity
        self._show_identity()

    # ── Overview ────────────────────────────────────────────────────

    def _refresh(self) -> None:
        if not aws_cli.aws_available():
            self._status_label.setText("  AWS CLI not installed")
            return
        profile, region = self._profile, self._region
        self._overview_request += 1
        request = self._overview_request
        self._pending = {rt.key for rt in RESOURCE_TYPES}
        self._status_label.setText(f"  {profile or 'default'} @ {region} — loading...")

        def part(key: str, section) -> None:
            # On the worker thread. Each service is shown as it answers:
            # waiting for all of them left the panel on "Loading…" for as
            # long as the slowest took.
            def show() -> None:
                if request == self._overview_request:
                    self._on_part(key, section)

            call_on_gui(show, owner=self)

        def done(data: dict) -> None:
            if request == self._overview_request:
                self._on_overview(data)

        def failed(exc: Exception) -> None:
            if request == self._overview_request:
                self._pending = set()
                self._status_label.setText(f"  Error: {exc}")
                if self._identity is None:  # nothing listed yet: don't sit on "Loading…"
                    self._show_hint(f"Error: {exc}")
                else:
                    self._populate_tree(final=False)  # no longer "Loading n more…"

        run_in_thread(
            lambda: fetch_overview(profile, region, part),
            done,
            failed,
            owner=self,
            name="aws-overview",
        )

    def _show_identity(self) -> None:
        if self._identity:
            account = self._identity.get("Account", "?")
            arn = self._identity.get("Arn", "")
            who = arn.rsplit("/", 1)[-1] if "/" in arn else arn
            self._identity_label.setText(f"Account {account} · {who}")
        else:
            self._identity_label.setText("")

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

    def _on_part(self, key: str, part) -> None:
        """One piece of the refresh under way has arrived."""
        if key == "identity":
            self._set_identity(part)
            return
        self._pending.discard(key)
        self._overview = self._with_section(key, list(part.get("rows") or []), part)
        self._populate_tree(final=False)
        total = len(RESOURCE_TYPES)
        self._status_label.setText(
            f"  {self._profile or 'default'} @ {self._region} — loading… "
            f"({total - len(self._pending)} of {total} services)"
        )

    def _on_overview(self, data: dict) -> None:
        self._set_identity(data.get("identity"))
        self._overview = data
        self._pending = set()
        errors: dict = data.get("errors", {})
        self._populate_tree()

        if "identity" in errors:
            self._status_label.setText(f"  {errors['identity']}")
            self._show_hint(errors["identity"])
            return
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
        epoch = self._context_epoch
        self._loading_more.add((request, key))
        self._populate_tree(final=False)

        def done(part: dict) -> None:
            self._loading_more.discard((request, key))
            if request != self._overview_request or epoch != self._context_epoch:
                return  # refreshed since: that listing starts again from the top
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
            if request == self._overview_request and epoch == self._context_epoch:
                self._populate_tree(final=False)
                self._status_label.setText(f"  Couldn't load more {title}: {exc}")

        run_in_thread(
            lambda: fetch_more(profile, region, key, token),
            done,
            failed,
            owner=self,
            name="aws-more",
        )

    def _on_section_toggled(self, item, expanded: bool) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not (isinstance(data, dict) and "section" in data):
            return
        key = data["section"]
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
        self._empty_note.setVisible(bool(self._empty_note.text()) and not needle)
        for i in range(self._tree.topLevelItemCount()):
            section = self._tree.topLevelItem(i)
            meta = section.data(0, Qt.ItemDataRole.UserRole)
            if not (isinstance(meta, dict) and "section" in meta):
                section.setHidden(bool(needle))
                continue
            visible = 0
            for j in range(section.childCount()):
                child = section.child(j)
                hay = f"{child.text(0)} {child.text(1)} {child.text(2)}".lower()
                data = child.data(0, Qt.ItemDataRole.UserRole)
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
            section.setHidden(bool(needle) and visible == 0)
            if needle and visible:
                section.setExpanded(True)

    # ── Details ─────────────────────────────────────────────────────

    def _show_in_details(
        self,
        title: str,
        argv: list[str],
        *,
        json_output: bool = True,
        summarize=None,
        describe: bool = False,
        keep_text: bool = False,
        after=None,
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
        self._details_title.setText(title)
        if not keep_text:
            self._details.setPlainText("Loading...")
        self._details_is_describe = describe
        self._details_request += 1
        request = self._details_request
        profile, region = self._profile, self._region
        self._details_context = (profile, region)

        def run(extra_argv: list[str]) -> tuple[str, int]:
            return aws_cli.run(extra_argv, profile=profile, region=region, timeout=30)

        def work():
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=2) as pool:
                extra = pool.submit(facts, run) if facts is not None else None
                main = aws_cli.run(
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
                self._details.setPlainText(f"Error: {exc}")

        run_in_thread(work, done, failed, owner=self, name="aws-details")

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
        self._details_row = data
        self._console_btn.setEnabled(rt.console_url is not None)
        self._show_in_details(
            f"{rt.heading or rt.title.split()[0].upper()} — "
            f"{data.get('name') or data.get('id', '')}",
            rt.describe(data),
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
        window = self.window()
        runner = getattr(window, "run_in_terminal", None)
        if runner is not None:
            runner(self.ssm_command_for(instance_id))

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
        who = self._signed_in_as()
        if who:
            text = f"{text}\n\n{who}."
        epoch = self._context_epoch
        return (
            self._ask(title, text) and epoch == self._context_epoch and who == self._signed_in_as()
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
            after=self._refresh_after_action,
        )

    def _rds_snapshots(self, db: dict) -> None:
        self._show_in_details(
            f"SNAPSHOTS — {db.get('cluster') or db['id']}", list_snapshots_command(db)
        )

    def _rds_snapshot(self, db: dict) -> None:
        """Take a manual snapshot: AWS's own backup of the whole instance."""
        cluster = db.get("cluster", "")
        what = f"cluster {cluster} (which {db['id']} belongs to)" if cluster else db["id"]
        epoch = self._context_epoch
        name, ok = QInputDialog.getText(
            self,
            "Create snapshot",
            f"Name for the snapshot of {what}:",
            text=default_snapshot_name(db),
        )
        if not ok or epoch != self._context_epoch:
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
            f"SNAPSHOT — {cluster or db['id']}", argv, after=self._refresh_after_action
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
            json_output=False,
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
            json_output=False,
        )

    def _invoke_lambda(self, name: str) -> None:
        epoch = self._context_epoch
        payload, ok = QInputDialog.getMultiLineText(
            self, "Invoke Lambda", f"JSON payload for {name}:", "{}"
        )
        if not ok or epoch != self._context_epoch:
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
        self._details_title.setText(f"INVOKE — {name}")
        self._details.setPlainText("Invoking...")
        self._details_is_describe = False
        self._details_request += 1
        request = self._details_request
        profile, region = self._profile, self._region
        self._details_context = (profile, region)

        def work():
            with tempfile.TemporaryDirectory() as tmp:
                payload_path = Path(tmp) / "payload.json"
                out_path = Path(tmp) / "response.json"
                payload_path.write_text(payload, encoding="utf-8")
                meta, code = aws_cli.run(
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
                self._details.setPlainText(f"Error: {exc}")

        run_in_thread(work, done, failed, owner=self, name="aws-lambda-invoke")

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
        window = self.window()
        chat = getattr(window, "chat_panel", None)
        if chat is None or not hasattr(chat, "prefill_input"):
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
        chat.prefill_input(
            f"Here is AWS output ({title}, profile {profile or 'default'}, "
            f"region {region}). Explain what it shows, flag anything wrong, "
            f"and tell me what to do next:\n\n```\n{text}\n```{note}"
        )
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

        _K8sDetailsWindow(self._details_title.text(), content, self).show()
