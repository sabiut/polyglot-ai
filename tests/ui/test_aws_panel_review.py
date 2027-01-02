"""AWS panel: the faults a review found, each pinned by the case that showed it.

- a refused region stayed in the field while actions went to the old one
- an invoke that failed late overwrote another resource's details
- secrets in the details reached the AI (chat draft and panel reading)
- a refresh showed nothing until the slowest service had answered
- a listing cut at its limit could not be continued

No AWS calls are made — ``aws_cli.run`` is stubbed.
"""

from __future__ import annotations

import json
import os
import threading

import pytest

pytest.importorskip("PyQt6")
os.environ.setdefault("POLYGLOT_AI_DISABLE_UPDATE_CHECK", "1")

from PyQt6.QtCore import Qt  # noqa: E402

import polyglot_ai.ui.panels.aws_panel as mod  # noqa: E402
from polyglot_ai.core import aws_cli, aws_redact, panel_state  # noqa: E402
from polyglot_ai.core.aws_resources import RESOURCE_TYPES  # noqa: E402
from polyglot_ai.ui.panels.aws_panel import AwsPanel, fetch_more, fetch_overview  # noqa: E402
from tests.ui.test_aws_panel import SAMPLE, _pump_until, _rows, _section, with_identity  # noqa: E402

# ``qapp`` is pytest-qt's, which keeps the one application for the whole run.

IDENTITY = '{"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/sam"}'


@pytest.fixture(autouse=True)
def _no_leaked_panel_state():
    yield
    panel_state.clear()


def _settle(seconds: float = 0.2) -> None:
    _pump_until(lambda: False, timeout_s=seconds)


# ── The region field ─────────────────────────────────────────────────


class TestARefusedRegion:
    @pytest.fixture
    def panel(self, qapp, monkeypatch):
        self.fetched = []
        monkeypatch.setattr(
            mod,
            "fetch_overview",
            lambda p, r, on_part=None, *, listing=None: self.fetched.append(r) or dict(SAMPLE),
        )
        monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
        panel = AwsPanel()
        panel._profile, panel._region = "default", "us-east-1"
        panel._region_combo.setCurrentText("us-east-1")
        return panel

    def _type(self, panel, text: str) -> None:
        from PyQt6.QtTest import QTest

        edit = panel._region_combo.lineEdit()
        edit.selectAll()
        QTest.keyClicks(edit, text)
        QTest.keyClick(edit, Qt.Key.Key_Return)

    def test_it_does_not_stay_in_the_field(self, panel):
        """It did: the field said one region and "Stop instance" went to another."""
        self._type(panel, "eu-wst")
        _settle()
        assert panel._region == "us-east-1" and self.fetched == []
        assert panel._region_combo.currentText() == "us-east-1"
        status = panel._status_label.text()
        assert "“eu-wst” isn't an AWS region" in status and "still on us-east-1" in status
        # ...and the confirmation names the region the field now shows.
        assert panel._where().startswith(panel._region_combo.currentText())

    def test_an_emptied_field_goes_back_to_the_region_in_use(self, panel):
        edit = panel._region_combo.lineEdit()
        edit.clear()
        edit.editingFinished.emit()
        assert panel._region_combo.currentText() == "us-east-1" and self.fetched == []

    def test_a_good_region_is_shown_the_way_it_is_used(self, panel):
        # One that is not in the list, so the field's own completion
        # has nothing to correct it to.
        self._type(panel, "AP-East-1 ")
        assert _pump_until(lambda: self.fetched == ["ap-east-1"])
        assert panel._region == "ap-east-1"
        assert panel._region_combo.currentText() == "ap-east-1"

    def test_and_so_is_one_that_arrives_in_a_single_step(self, panel):
        """Enter is followed by the field losing focus, which tidied it up by accident."""
        panel._region_combo.setEditText("AP-East-1 ")
        panel._on_region_changed(panel._region_combo.currentText())
        assert panel._region == "ap-east-1"
        assert panel._region_combo.currentText() == "ap-east-1"

    def test_the_same_region_again_does_nothing(self, panel):
        self._type(panel, "us-east-1")
        _settle()
        assert self.fetched == [] and panel._status_label.text() == "  AWS: checking..."


# ── A Lambda invoke that fails late ──────────────────────────────────


class TestALateInvoke:
    @pytest.fixture
    def panel(self, qapp, monkeypatch):
        self.gate = threading.Event()
        self.fail = True

        def run(argv, **kw):
            if argv[:2] == ["lambda", "invoke"]:
                self.gate.wait(3)
                if self.fail:
                    raise OSError("the response could not be written")
                return '{"StatusCode": 200}', 0
            if argv[:2] == ["ec2", "describe-instances"]:
                return '{"Reservations": [{"Instances": [{"InstanceId": "i-0abc"}]}]}', 0
            return "{}", 0

        monkeypatch.setattr(aws_cli, "run", with_identity(run))
        monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
        monkeypatch.setattr(mod.QInputDialog, "getMultiLineText", lambda *a, **kw: ("{}", True))
        monkeypatch.setattr(AwsPanel, "_SELECT_DEBOUNCE_MS", 0)
        panel = AwsPanel()
        monkeypatch.setattr(panel, "_confirm", lambda title, text: True)
        panel._profile, panel._region = "work", "eu-west-1"
        panel._on_overview(SAMPLE)
        yield panel
        self.gate.set()

    def test_its_error_does_not_replace_another_resources_details(self, panel):
        panel._invoke_lambda("api-handler")
        assert panel._details.toPlainText() == "Invoking..."
        # The user moves on while it is still running.
        panel._tree.setCurrentItem(_section(panel, "ec2").child(0))
        assert _pump_until(lambda: "i-0abc" in panel._details.toPlainText())
        shown = panel._details.toPlainText()

        self.gate.set()
        _settle(0.4)
        assert panel._details.toPlainText() == shown
        assert panel._details_title.text().startswith("EC2")

    def test_its_error_is_shown_when_the_pane_is_still_its_own(self, panel):
        panel._invoke_lambda("api-handler")
        self.gate.set()
        assert _pump_until(lambda: panel._details.toPlainText().startswith("Error:"))
        assert "could not be written" in panel._details.toPlainText()

    def test_a_late_success_is_dropped_the_same_way(self, panel):
        self.fail = False
        panel._invoke_lambda("api-handler")
        panel._tree.setCurrentItem(_section(panel, "ec2").child(0))
        assert _pump_until(lambda: "i-0abc" in panel._details.toPlainText())
        self.gate.set()
        _settle(0.4)
        assert "StatusCode" not in panel._details.toPlainText()


# ── Which account a confirmation is about ────────────────────────────


class TestConfirmationsNameTheAccount:
    @pytest.fixture
    def panel(self, qapp, monkeypatch):
        self.asked = []
        monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
        monkeypatch.setattr(aws_cli, "run", lambda argv, **kw: ("{}", 0))
        monkeypatch.setattr(
            mod, "fetch_overview", lambda p, r, on_part=None, *, listing=None: dict(SAMPLE)
        )
        monkeypatch.setattr(AwsPanel, "_FOLLOW_UP_REFRESH_MS", 0)
        panel = AwsPanel()
        monkeypatch.setattr(panel, "_ask", lambda title, text: self.asked.append(text) or False)
        panel._profile, panel._region = "work", "eu-west-1"
        return panel

    def test_a_user(self, panel):
        panel._on_overview(SAMPLE)
        panel._ec2_action("stop-instances", "i-0abc", "Stop")
        (text,) = self.asked
        assert "in eu-west-1 (profile work)?" in text
        assert text.endswith("Account 123456789012, signed in as user sum.")

    def test_an_assumed_role_is_named_by_the_role_not_the_session(self, panel):
        arn = "arn:aws:sts::999900001111:assumed-role/ProdAdmin/sam@example.com"
        panel._on_overview(dict(SAMPLE, identity={"Account": "999900001111", "Arn": arn}))
        panel._ecs_redeploy("prod", "web")
        assert self.asked[0].endswith("Account 999900001111, signed in as role ProdAdmin.")

    def test_the_root_user(self, panel):
        arn = "arn:aws:iam::999900001111:root"
        panel._on_overview(dict(SAMPLE, identity={"Account": "999900001111", "Arn": arn}))
        panel._eks_update_kubeconfig("prod")
        assert self.asked[0].endswith("Account 999900001111, signed in as root.")

    def test_nothing_is_claimed_before_the_account_is_known(self, panel):
        panel._ec2_action("stop-instances", "i-0abc", "Stop")
        assert not self.asked
        assert "Verify the account" in panel._status_label.text()


class TestAddToKubeconfig:
    """The status said "added" as soon as the command was started."""

    @pytest.fixture
    def panel(self, qapp, monkeypatch):
        self.gate = threading.Event()
        self.answer = ("Updated context prod", 0)

        def run(argv, **kw):
            assert argv == ["eks", "update-kubeconfig", "--name", "prod"]
            self.gate.wait(3)
            return self.answer

        monkeypatch.setattr(aws_cli, "run", with_identity(run))
        monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
        panel = AwsPanel()
        monkeypatch.setattr(panel, "_confirm", lambda title, text: True)
        panel._profile, panel._region = "work", "eu-west-1"
        panel._on_overview(SAMPLE)
        yield panel
        self.gate.set()

    def test_success_is_reported_once_it_has_happened(self, panel):
        panel._eks_update_kubeconfig("prod")
        assert "added to kubeconfig" not in panel._status_label.text()
        self.gate.set()
        assert _pump_until(lambda: "prod added to kubeconfig" in panel._status_label.text())

    def test_a_failure_is_not_reported_as_added(self, panel):
        self.answer = ("Access denied", 255)
        panel._eks_update_kubeconfig("prod")
        self.gate.set()
        assert _pump_until(lambda: "Access denied" in panel._details.toPlainText())
        assert "added to kubeconfig" not in panel._status_label.text()


# ── What the AI is shown ─────────────────────────────────────────────

FUNCTION = {
    "FunctionName": "api-handler",
    "Environment": {"Variables": {"FAVOURITE_COLOUR": "teal-9-horse", "STAGE": "production-eu"}},
}
RESPONSE = {
    "statusCode": 200,
    "headers": {"Authorization": "Bearer dummy-token-not-real-1234", "Content-Type": "text/plain"},
}
SECRETS = ("teal-9-horse", "production-eu", "dummy-token-not-real-1234")


class TestWhatTheAiIsShown:
    @pytest.fixture
    def panel(self, qapp):
        self.sent = []
        test = self

        class _Chat:
            def prefill_input(self, text):
                test.sent.append(text)

        panel = AwsPanel()
        panel.chat_panel = _Chat()  # the panel is its own window here
        panel._details_title.setText("INVOKE — api-handler")
        panel._details.setPlainText(
            "Response:\n"
            + json.dumps(RESPONSE, indent=2)
            + "\n\nConfiguration:\n"
            + json.dumps(FUNCTION, indent=2)
        )
        return panel

    def test_the_chat_draft_has_no_bearer_token_and_no_environment_value(self, panel):
        """Both got through: neither looks like a credential to a pattern."""
        panel._send_details_to_ai()
        (draft,) = self.sent
        for secret in SECRETS:
            assert secret not in draft
        # What the model needs to be useful is still there...
        for kept in ("api-handler", "FAVOURITE_COLOUR", "STAGE", '"statusCode": 200', "text/plain"):
            assert kept in draft
        # ...and it is told the gaps are gaps.
        assert draft.rstrip().endswith(aws_redact.NOTE)

    def test_the_panel_itself_still_shows_them(self, panel):
        """Withheld from the provider, not from the person looking at their own account."""
        panel._send_details_to_ai()
        for secret in SECRETS:
            assert secret in panel._details.toPlainText()

    def test_nothing_withheld_means_nothing_said_about_it(self, panel):
        panel._details.setPlainText('{"Reservations": []}')
        panel._send_details_to_ai()
        assert aws_redact.MARK not in self.sent[0] and aws_redact.NOTE not in self.sent[0]

    def test_a_long_answer_is_cut_after_the_secrets_are_out(self, panel):
        padded = dict(Description="x" * 11_900, **FUNCTION)
        panel._details.setPlainText(json.dumps(padded, indent=2))
        panel._send_details_to_ai()
        assert "(truncated)" in self.sent[0]
        for secret in SECRETS:
            assert secret not in self.sent[0]

    def test_the_ai_reading_the_panel_is_shown_the_same(self, panel):
        from polyglot_ai.ui.panel_text import describe

        read = describe(panel)
        assert "INVOKE — api-handler" in read and "FAVOURITE_COLOUR" in read
        for secret in SECRETS:
            assert secret not in read

    def test_and_so_is_the_panel_read_tool(self, panel):
        import asyncio

        from polyglot_ai.core.ai.tools.panel_tools import panel_read
        from polyglot_ai.ui.panel_text import describe

        panel_state.set_panel_reader("aws", "AWS", lambda: describe(panel))
        answer = json.loads(asyncio.run(panel_read({"panel": "aws"})))
        assert answer["available"] and "FAVOURITE_COLOUR" in answer["text"]
        for secret in SECRETS:
            assert secret not in answer["text"]


# ── Services arrive one at a time ────────────────────────────────────


def _account(gate: threading.Event | None = None, slow: str = "rds"):
    """A stub ``aws`` with one function, where ``slow`` waits for ``gate``."""
    calls = []

    def run(argv, **kw):
        calls.append(list(argv))
        if argv[:2] == ["sts", "get-caller-identity"]:
            return IDENTITY, 0
        if gate is not None and argv[0] == slow:
            gate.wait(3)
        if argv[:2] == ["lambda", "list-functions"]:
            return '{"Functions": [{"FunctionName": "api-handler", "Runtime": "python3.12"}]}', 0
        if argv[:2] == ["lambda", "get-function-configuration"]:
            return '{"FunctionName": "api-handler", "Runtime": "python3.12"}', 0
        return "{}", 0

    run.calls = calls
    return run


class TestServicesArriveOneAtATime:
    def test_the_fetch_reports_each_piece_as_it_arrives(self, monkeypatch):
        monkeypatch.setattr(aws_cli, "run", _account())
        parts = []
        data = fetch_overview("default", "us-east-1", lambda key, part: parts.append((key, part)))
        keys = [key for key, _ in parts]
        assert keys[0] == "identity" and parts[0][1]["Account"] == "111122223333"
        assert sorted(keys[1:]) == sorted(rt.key for rt in RESOURCE_TYPES)  # each, once
        told = dict(parts)
        assert [row["name"] for row in told["lambda"]["rows"]] == ["api-handler"]
        assert told["lambda"]["rows"][0]["type"] == "lambda"
        assert told["ec2"] == {"rows": [], "error": "", "note": "", "token": ""}
        # What it returns at the end is what it always returned.
        assert [row["name"] for row in data["lambda"]] == ["api-handler"]
        assert data["errors"] == {} and data["tokens"] == {}

    def test_a_refused_service_says_so_in_its_own_piece(self, monkeypatch):
        def run(argv, **kw):
            if argv[:2] == ["sts", "get-caller-identity"]:
                return IDENTITY, 0
            if argv[0] == "rds":
                return "Error: Access denied — this profile isn't allowed to call X.", 254
            return "{}", 0

        monkeypatch.setattr(aws_cli, "run", run)
        told = {}
        fetch_overview("default", "us-east-1", told.__setitem__)
        assert told["rds"]["error"].startswith("Access denied") and told["rds"]["rows"] == []
        assert told["ec2"]["error"] == ""

    @pytest.fixture
    def loading(self, qapp, monkeypatch):
        """A panel part-way through a refresh: everything but RDS has answered."""
        self.gate = threading.Event()
        self.run = _account(self.gate)
        monkeypatch.setattr(aws_cli, "run", self.run)
        monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
        panel = AwsPanel()
        panel._profile, panel._region = "default", "us-east-1"
        panel._context_changed()
        total = len(RESOURCE_TYPES)
        assert _pump_until(
            lambda: f"({total - 1} of {total} services)" in panel._status_label.text()
        )
        yield panel
        # Drop the rest of the refresh. Finished during a later test, it
        # read the open row's details again through that test's ``aws``.
        panel._overview_request += 1
        self.gate.set()

    def test_one_slow_service_holds_up_only_itself(self, loading):
        """Everything waited for the slowest: sixteen answers sat behind "Loading…"."""
        panel = loading
        rows = _rows(panel)
        assert rows["Lambda (1)"] == ["api-handler"]
        assert "Loading 1 more service…" in rows
        assert "111122223333" in panel._identity_label.text()
        # A service is not "none here" until it has said so.
        assert "DynamoDB tables" in panel._empty_note.text()
        assert "RDS databases" not in panel._empty_note.text()

        self.gate.set()
        # The totals come last, after the slow service's own piece is shown.
        assert _pump_until(lambda: "1 resources in 1 services" in panel._status_label.text())
        assert "RDS databases" in panel._empty_note.text()
        assert "Loading 1 more service…" not in _rows(panel)

    def test_a_piece_of_a_refresh_that_was_replaced_is_dropped(self, qapp, monkeypatch):
        """The first region's slow service answers after the second region's listing."""
        gate = threading.Event()

        def run(argv, **kw):
            if argv[:2] == ["sts", "get-caller-identity"]:
                return IDENTITY, 0
            if argv[:2] == ["lambda", "list-functions"]:
                if kw.get("region") == "us-east-1":
                    gate.wait(3)
                name = "old-fn" if kw.get("region") == "us-east-1" else "new-fn"
                return json.dumps({"Functions": [{"FunctionName": name}]}), 0
            return "{}", 0

        monkeypatch.setattr(aws_cli, "run", run)
        monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
        panel = AwsPanel()
        panel._profile, panel._region = "default", "us-east-1"
        panel._refresh()
        panel._on_region_changed("eu-west-1")
        assert _pump_until(lambda: "1 resources in" in panel._status_label.text())
        assert _rows(panel)["Lambda (1)"] == ["new-fn"]

        gate.set()
        _settle(0.5)
        assert _rows(panel)["Lambda (1)"] == ["new-fn"]
        assert "eu-west-1 — 1 resources in" in panel._status_label.text()

    def test_a_row_can_be_opened_while_the_rest_is_loading(self, loading):
        panel = loading
        panel._tree.setCurrentItem(_section(panel, "lambda").child(0))
        assert _pump_until(lambda: "python3.12" in panel._details.toPlainText())

    def test_the_details_are_read_again_once_not_once_per_service(self, qapp, monkeypatch):
        run = _account()
        monkeypatch.setattr(aws_cli, "run", run)
        monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
        monkeypatch.setattr(AwsPanel, "_SELECT_DEBOUNCE_MS", 0)
        panel = AwsPanel()
        panel._profile, panel._region = "default", "us-east-1"
        panel._on_overview(fetch_overview("default", "us-east-1"))
        panel._tree.setCurrentItem(_section(panel, "lambda").child(0))
        assert _pump_until(lambda: "python3.12" in panel._details.toPlainText())

        def describes() -> int:
            return sum(argv[:2] == ["lambda", "get-function-configuration"] for argv in run.calls)

        before = describes()
        panel._refresh()
        assert _pump_until(lambda: "1 resources in" in panel._status_label.text())
        _settle(0.3)
        assert describes() == before + 1
        assert panel._tree.currentItem().text(0) == "api-handler"  # still selected

    def test_a_click_is_not_lost_to_the_next_service_arriving(self, qapp):
        """The rebuild cleared the selection, and with it the click that was waiting."""
        panel = AwsPanel()
        panel._on_overview(SAMPLE)
        panel._tree.setCurrentItem(_section(panel, "ec2").child(0))
        assert panel._select_timer.isActive()  # its details not yet asked for

        panel._on_part("s3", {"rows": [], "error": "", "note": "", "token": ""})
        assert panel._tree.currentItem().text(0) == "web-1  (i-0abc)"
        assert panel._select_timer.isActive()
        # Not left to fire during a later test, where it fetched the
        # details on a background thread through whatever ``aws`` was there.
        panel._select_timer.stop()

    def test_a_piece_does_not_change_the_callers_own_data(self, qapp):
        panel = AwsPanel()
        mine = dict(SAMPLE)
        panel._on_overview(mine)
        panel._on_part("s3", {"rows": [], "error": "refused", "note": "", "token": ""})
        assert mine == SAMPLE and "errors" in SAMPLE and SAMPLE["errors"] == {}
        assert "refused" in _rows(panel)["S3 buckets (0)"]

    def test_the_tree_stays_where_it_was_scrolled_to(self, qapp):
        panel = AwsPanel()
        panel.resize(320, 260)
        # Showing the panel for the first time loads the account: here
        # that was the developer's own, through the real ``aws`` program,
        # and its answer could arrive mid-test and rebuild the tree.
        panel._loaded_once = True
        panel.show()
        many = [
            {
                "type": "ec2",
                "id": f"i-{n:04}",
                "name": "",
                "label": f"i-{n:04}",
                "status": "running",
            }
            for n in range(200)
        ]
        panel._on_overview(dict(SAMPLE, ec2=many))
        bar = panel._tree.verticalScrollBar()
        assert _pump_until(lambda: bar.maximum() > 50)
        bar.setValue(bar.maximum() // 2)
        where = bar.value()

        panel._on_part("s3", {"rows": [], "error": "", "note": "", "token": ""})
        assert _pump_until(lambda: bar.value() == where)
        panel.close()

    def test_a_refresh_waits_for_an_open_menu(self, qapp, monkeypatch):
        """The menu's actions hold the row; rebuilding the tree deleted it under them."""
        panel = AwsPanel()
        panel._on_overview(SAMPLE)
        row = _section(panel, "ec2").child(0)
        monkeypatch.setattr(panel._tree, "itemAt", lambda pos: row)
        seen = []

        def exec_(menu, *args):
            panel._on_overview(dict(SAMPLE, ec2=[]))  # a refresh lands while it is open
            seen.append(row.text(0))  # ...and the row is still there to act on

        monkeypatch.setattr(mod.QMenu, "exec", exec_)
        from PyQt6.QtCore import QPoint

        panel._show_context_menu(QPoint(0, 0))
        assert seen == ["web-1  (i-0abc)"]
        assert not any(title.startswith("EC2") for title in _rows(panel))  # then it lands


# ── Listings that stop at their limit ────────────────────────────────


def _paged(pages: dict[str, tuple[list[str], str]], fail: set[str] | None = None):
    """A stub ``aws`` whose Lambda listing comes in ``pages``: token → (names, next)."""
    calls = []

    def run(argv, **kw):
        calls.append(list(argv))
        if argv[:2] == ["sts", "get-caller-identity"]:
            return IDENTITY, 0
        if argv[:2] == ["lambda", "list-functions"]:
            token = argv[argv.index("--starting-token") + 1] if "--starting-token" in argv else ""
            if fail and token in fail:
                return "Error: AccessDenied for this listing", 255
            names, following = pages[token]
            answer = {"Functions": [{"FunctionName": name} for name in names]}
            if following:
                answer["NextToken"] = following
            return json.dumps(answer), 0
        return "{}", 0

    run.calls = calls
    return run


class TestLoadMore:
    PAGES = {"": (["a", "b"], "t1"), "t1": (["c", "d"], "t2"), "t2": (["e"], "")}

    def test_the_fetch_keeps_the_place_it_stopped_at(self, monkeypatch):
        monkeypatch.setattr(aws_cli, "run", _paged(self.PAGES))
        data = fetch_overview("default", "us-east-1")
        assert data["tokens"] == {"lambda": "t1"}
        assert data["notes"]["lambda"] == "Only the first 200 are shown — there are more."

        more = fetch_more("default", "us-east-1", "lambda", "t1")
        assert [row["name"] for row in more["rows"]] == ["c", "d"]
        assert more["rows"][0]["type"] == "lambda" and more["token"] == "t2"
        last = fetch_more("default", "us-east-1", "lambda", "t2")
        assert [row["name"] for row in last["rows"]] == ["e"] and last["token"] == ""

    def test_only_the_listing_itself_is_continued(self, monkeypatch):
        """The token belongs to the call that left it, not to the lookups beside it."""
        calls = []

        def run(argv, **kw):
            calls.append(list(argv))
            if argv[:2] == ["ecr", "describe-repositories"]:
                return '{"repositories": [{"repositoryName": "web"}], "NextToken": "t2"}', 0
            return '{"imageDetails": []}', 0  # the count of images in each repository

        monkeypatch.setattr(aws_cli, "run", run)
        more = fetch_more("default", "us-east-1", "ecr", "t1")
        assert [row["name"] for row in more["rows"]] == ["web"] and more["token"] == "t2"
        assert len(calls) == 2 and calls[1][:2] == ["ecr", "describe-images"]
        assert [argv for argv in calls if "--starting-token" in argv] == [
            ["ecr", "describe-repositories", "--max-items", "200", "--starting-token", "t1"]
        ]

    @pytest.fixture
    def panel(self, qapp, monkeypatch):
        self.run = _paged(self.PAGES)
        monkeypatch.setattr(aws_cli, "run", self.run)
        monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
        panel = AwsPanel()
        panel._profile, panel._region = "default", "us-east-1"
        panel._on_overview(fetch_overview("default", "us-east-1"))
        return panel

    @staticmethod
    def _more(panel):
        section = _section(panel, "lambda")
        return section.child(section.childCount() - 1)

    def test_a_cut_listing_offers_the_rest(self, panel):
        """It only said there were more, with no way to see them."""
        assert _rows(panel)["Lambda (2+)"] == ["a", "b", "Load more…  (the first 2 are shown)"]
        assert self._more(panel).flags() & Qt.ItemFlag.ItemIsEnabled

        panel._on_item_clicked(self._more(panel), 0)
        assert _rows(panel)["Lambda (2+)"][-1] == "Loading more…"
        assert _pump_until(lambda: "Lambda (4+)" in _rows(panel))
        assert _rows(panel)["Lambda (4+)"] == [
            "a",
            "b",
            "c",
            "d",
            "Load more…  (the first 4 are shown)",
        ]

        panel._on_item_clicked(self._more(panel), 0)
        assert _pump_until(lambda: "Lambda (5)" in _rows(panel))
        assert _rows(panel)["Lambda (5)"] == ["a", "b", "c", "d", "e"]  # complete: nothing to offer
        assert "that is all of them" in panel._status_label.text()

    def test_a_second_click_while_it_loads_asks_once(self, panel):
        panel._on_item_clicked(self._more(panel), 0)
        panel._on_item_clicked(self._more(panel), 0)
        assert _pump_until(lambda: "Lambda (4+)" in _rows(panel))
        _settle()
        assert sum("--starting-token" in argv for argv in self.run.calls) == 1

    def test_not_while_a_refresh_is_still_arriving(self, panel):
        """The refresh ends by putting its own listing in place: the extra rows would go."""
        panel._pending = {"rds"}
        panel._on_item_clicked(self._more(panel), 0)
        _settle()
        assert not any("--starting-token" in argv for argv in self.run.calls)
        assert "Still refreshing" in panel._status_label.text()
        assert _rows(panel)["Lambda (2+)"][-1].startswith("Load more…")

    def test_the_row_is_not_a_resource(self, panel):
        """Selecting it describes nothing, and it is not counted or given a menu."""
        from PyQt6.QtCore import QPoint

        before = list(self.run.calls)
        panel._on_item_selected(self._more(panel), None)
        panel._tree.itemAt = lambda pos: self._more(panel)
        panel._show_context_menu(QPoint(0, 0))  # returns without opening one
        assert self.run.calls == before
        section = _section(panel, "lambda")
        panel._on_item_clicked(section, 0)
        assert section.text(0) == "▸  Lambda (2+)"

    def test_a_refused_page_can_be_asked_for_again(self, qapp, monkeypatch):
        denied = {"t1"}
        run = _paged(self.PAGES, fail=denied)
        monkeypatch.setattr(aws_cli, "run", run)
        monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
        panel = AwsPanel()
        panel._on_overview(fetch_overview("default", "us-east-1"))
        panel._on_item_clicked(self._more(panel), 0)
        assert _pump_until(lambda: "Couldn't load more Lambda" in panel._status_label.text())
        assert "AccessDenied" in panel._status_label.text()
        assert _rows(panel)["Lambda (2+)"] == ["a", "b", "Load more…  (the first 2 are shown)"]
        denied.clear()
        panel._on_item_clicked(self._more(panel), 0)
        assert _pump_until(lambda: "Lambda (4+)" in _rows(panel))

    def test_expired_page_clears_old_account_instead_of_reusing_token(self, panel, monkeypatch):
        def run(argv, **kw):
            if "--starting-token" in argv:
                return "Error: Your AWS session has expired — run `aws sso login`.", 255
            return self.run(argv, **kw)

        monkeypatch.setattr(aws_cli, "run", run)
        panel._on_item_clicked(self._more(panel), 0)
        assert _pump_until(lambda: panel._recovery.title.text() == "Session expired")
        assert not panel._context.authenticated
        assert not panel._overview["tokens"] and not panel._overview["lambda"]

    def test_a_page_that_arrives_after_a_refresh_is_dropped(self, qapp, monkeypatch):
        gate = threading.Event()
        inner = _paged(self.PAGES)

        def run(argv, **kw):
            if "--starting-token" in argv:
                gate.wait(3)
            return inner(argv, **kw)

        monkeypatch.setattr(aws_cli, "run", run)
        monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
        panel = AwsPanel()
        panel._profile, panel._region = "default", "us-east-1"
        panel._on_overview(fetch_overview("default", "us-east-1"))
        panel._on_item_clicked(self._more(panel), 0)

        panel._refresh()  # the listing starts again from the top
        assert _pump_until(lambda: "resources in" in panel._status_label.text())
        gate.set()
        _settle(0.4)
        assert _rows(panel)["Lambda (2+)"] == ["a", "b", "Load more…  (the first 2 are shown)"]

    def test_a_listing_with_a_fixed_cap_still_just_says_so(self, qapp):
        """ECS stops at a number of its own; there is no place to continue from."""
        note = "Only the first 20 of 25 clusters are shown."
        panel = AwsPanel()
        panel._on_overview(dict(SAMPLE, notes={"ec2": note}))
        last = _section(panel, "ec2").child(2)
        assert last.text(0) == note and last.flags() == Qt.ItemFlag.NoItemFlags

    def test_search_reaches_resources_on_later_pages(self, panel):
        panel._filter.setText("c")
        assert not _section(panel, "lambda").isHidden()
        assert not self._more(panel).isHidden()
        assert "no matches" in self._more(panel).text(0)
        panel._on_item_clicked(self._more(panel), 0)
        assert _pump_until(lambda: panel._find_item("lambda", "c") is not None)
        assert not panel._find_item("lambda", "c").isHidden()
        assert panel._find_item("lambda", "a").isHidden()
        assert not self._more(panel).isHidden()

    def test_repeated_ids_across_and_within_pages_are_shown_once(self, panel, monkeypatch):
        monkeypatch.setattr(aws_cli, "run", _paged({"t1": (["b", "c", "c"], "")}))
        panel._load_more("lambda")
        assert _pump_until(lambda: not panel._loading_more)
        assert [r["id"] for r in panel._overview["lambda"]] == ["a", "b", "c"]

    def test_alarm_priority_applies_to_the_whole_listing(self, qapp, monkeypatch):
        def run(argv, **kwargs):
            if argv[0] == "sts":
                return IDENTITY, 0
            if argv[0] != "cloudwatch":
                return "{}", 0
            if "--starting-token" in argv:
                return '{"MetricAlarms":[{"AlarmName":"urgent","StateValue":"ALARM"}]}', 0
            return '{"MetricAlarms":[{"AlarmName":"ok","StateValue":"OK"}],"NextToken":"t"}', 0

        monkeypatch.setattr(aws_cli, "run", run)
        panel = AwsPanel()
        panel._on_overview(fetch_overview("default", "us-east-1"))
        panel._load_more("alarms")
        assert _pump_until(lambda: not panel._loading_more)
        assert [r["id"] for r in panel._overview["alarms"]] == ["urgent", "ok"]

    def test_new_account_invalidates_rows_details_and_confirmation(self, panel, monkeypatch):
        panel._details_row = panel._overview["lambda"][0]
        panel._details.setPlainText("old details")
        panel._console_btn.setEnabled(True)
        request = panel._details_request
        panel._pending = {"lambda"}

        def accept_after_switch(*args):
            panel._on_part(
                "identity", {"Account": "999900001111", "Arn": "arn:aws:iam::999900001111:root"}
            )
            return True

        monkeypatch.setattr(panel, "_ask", accept_after_switch)
        assert not panel._confirm("Invoke", "Invoke a?")
        assert panel._details_request > request
        assert not panel._details.toPlainText() and panel._details_row is None
        assert not panel._console_btn.isEnabled()
        assert not panel._overview["tokens"] and not panel._overview["lambda"]
        assert panel._find_item("lambda", "a") is None
        assert panel._pending == {"lambda"}
        panel._on_part("lambda", {"rows": [{"type": "lambda", "id": "new", "label": "new"}]})
        assert panel._find_item("lambda", "new") is not None

    def test_switch_during_payload_entry_cancels_invoke(self, panel, monkeypatch):
        def switch(*args):
            panel._on_part(
                "identity", {"Account": "999900001111", "Arn": "arn:aws:iam::999900001111:root"}
            )
            return "{}", True

        monkeypatch.setattr(mod.QInputDialog, "getMultiLineText", switch)
        monkeypatch.setattr(panel, "_confirm", lambda *args: pytest.fail("stale invocation"))
        panel._invoke_lambda("a")

    def test_switch_drops_an_inflight_page(self, panel, monkeypatch):
        callbacks = []
        monkeypatch.setattr(
            mod, "run_in_thread", lambda work, done, failed, **kw: callbacks.append(done)
        )
        panel._load_more("lambda")
        panel._on_part(
            "identity", {"Account": "999900001111", "Arn": "arn:aws:iam::999900001111:root"}
        )
        callbacks[0]({"rows": [{"id": "old", "label": "old"}], "token": "old-token"})
        assert not panel._overview["lambda"] and not panel._overview["tokens"]
        assert not panel._loading_more
