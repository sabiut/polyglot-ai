"""Costs, activity, idle findings and the live expanded resource browser."""

from datetime import date
import json
import pytest
from PyQt6.QtCore import Qt

from polyglot_ai.core import aws_advisor, aws_cli
from polyglot_ai.ui import panel_text
from polyglot_ai.ui.panels import aws_panel as mod
from tests.ui.test_aws_connection import panel as panel  # noqa: F401
from tests.ui.test_aws_panel import SAMPLE


ACCOUNT = SAMPLE["identity"]["Account"]
REGION = "ap-southeast-2"
END = date(2026, 3, 3)
FINDING = {
    "accountId": ACCOUNT,
    "resourceArn": f"arn:aws:ec2:{REGION}:{ACCOUNT}:volume/vol-private",
    "resourceId": "vol-private",
    "resourceType": "EbsVolume",
    "finding": "Unattached",
    "lookBackPeriodInDays": 14.0,
    "lastRefreshTimestamp": "2026-03-01T00:00:00Z",
    "savingsOpportunity": {"estimatedMonthlySavings": {"value": 12.4, "currency": "USD"}},
    "tags": [{"key": "PRIVATE_TAG"}],
}


def costs(amount):
    return {
        "Estimated": True,
        "Groups": [
            {
                "Keys": ["Amazon EC2"],
                "Metrics": {"UnblendedCost": {"Amount": amount, "Unit": "USD"}},
            }
        ],
    }


def reply(args, **kwargs):
    if "before_launch" in kwargs:
        kwargs["before_launch"]()
    return json.dumps(
        {
            "sts": SAMPLE["identity"],
            "ce": {"ResultsByTime": [costs("7.20"), costs("0.12")]},
            "compute-optimizer": {"idleRecommendations": [FINDING]},
            "cloudwatch": {
                "MetricDataResults": [
                    {"Id": "m0", "StatusCode": "Complete", "Values": [2.0, 3.0]},
                    {"Id": "m1", "StatusCode": "Complete", "Values": [0]},
                ]
            },
        }[args[0]]
    ), 0


def test_scoped_report_commands_and_separate_evidence(panel):
    panel._on_overview(SAMPLE)
    calls = []

    def run(args, **kw):
        calls.append((args, kw))
        return reply(args)

    result = aws_advisor.report(run, panel._context, SAMPLE, END, {"costs", "idle", "activity"})
    assert len(calls) == 3
    assert all(kw["profile"] == "default" and "--no-paginate" in args for args, kw in calls)
    (ce, billing), (optimizer, regional), (cw, metrics) = calls
    assert billing["region"] == "us-east-1" and regional["region"] == metrics["region"] == REGION
    assert json.loads(ce[ce.index("--filter") + 1]) == {
        "Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [ACCOUNT]}
    }
    assert "Start=2026-02-01,End=2026-03-03" in ce
    assert optimizer[optimizer.index("--account-ids") + 1] == ACCOUNT
    assert "2026-02-17T00:00:00Z" in cw and "2026-03-03T00:00:00Z" in cw
    assert "7.32 USD" in result["costs"].summary and "estimated" in result["costs"].summary
    assert result["idle"].rows[0][2:5] == ("Unattached", "12.40 USD", "14 days")
    assert "PRIVATE_TAG" not in repr(result)
    assert result["activity"].rows[0][2] == "Activity observed"
    assert result["activity"].rows[1][2] == "No activity recorded"


def test_idle_omits_unverified_and_cross_account_rows():
    other = "987654321098"
    bad = [
        dict(FINDING, resourceId="wrong", **override)
        for override in [
            {"accountId": other},
            {"resourceArn": FINDING["resourceArn"].replace(REGION, "us-east-1")},
            {"resourceArn": FINDING["resourceArn"].replace(ACCOUNT, other)},
            {"finding": "Unclear"},
            {"resourceArn": ""},
        ]
    ]
    result = aws_advisor._idle({"idleRecommendations": [*bad, FINDING]}, ACCOUNT, REGION)
    assert len(result.rows) == 1 and "wrong" not in repr(result) and "Partial" in result.summary


@pytest.mark.parametrize("error", ["Error: AccessDenied token=PRIVATE", "not json PRIVATE"])
def test_permissions_and_malformed_reports_do_not_hide_other_sources(panel, error):
    panel._on_overview(SAMPLE)

    def run(args, **kw):
        if args[0] == "ce":
            return error, int(error.startswith("Error:"))
        return reply(args)

    result = aws_advisor.report(run, panel._context, {}, END, {"costs", "idle", "activity"})
    assert "Unavailable" in result["costs"].summary and "PRIVATE" not in repr(result)
    assert result["idle"].rows and "No supported" in result["activity"].summary


def test_no_inferred_idleness_or_automatic_extra_pages(panel):
    panel._on_overview(SAMPLE)
    inventory = {"lambda": [{"name": f"fn-{i}"} for i in range(70)], "rds": [{"name": "db"}]}
    calls = []

    def run(args, **kw):
        calls.append(args)
        if args[0] == "ce":
            return json.dumps({"ResultsByTime": [costs("8")], "NextPageToken": "PRIVATE"}), 0
        if args[0] == "compute-optimizer":
            return json.dumps({"idleRecommendations": [], "nextToken": "PRIVATE"}), 0
        queries = json.loads(args[args.index("--metric-data-queries") + 1])
        assert len(queries) == 50 and queries[1]["MetricStat"]["Metric"]["Namespace"] == "AWS/RDS"
        return json.dumps(
            {
                "MetricDataResults": [
                    {"Id": "m0", "StatusCode": "PartialData", "Values": [0]},
                    {"Id": "m1", "StatusCode": "Complete", "Values": []},
                ]
            }
        ), 0

    result = aws_advisor.report(run, panel._context, inventory, END, {"costs", "idle", "activity"})
    assert len(calls) == 3 and all("Partial" in s.summary for s in result.values())
    assert "PRIVATE" not in repr(result)
    assert {r[2] for r in result["activity"].rows} == {"Unavailable", "No data"}


def test_advisor_explicit_and_private(panel, qtbot, monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(args[0])
        return reply(args, **kwargs)

    monkeypatch.setattr(aws_cli, "run", run)
    panel._on_overview(SAMPLE)
    panel._advisor_btn.click()
    dialog = panel._advisor
    assert not calls and dialog.isVisible()
    dialog.options["costs"].click()
    dialog.run.click()
    qtbot.waitUntil(lambda: not dialog.busy)
    assert calls == ["sts", "compute-optimizer", "cloudwatch", "sts"]
    assert not dialog.tabs.isTabVisible(0)
    row = dialog.tables["idle"].topLevelItem(0)
    assert row.text(0) == "vol-private" and "vol-private" not in panel_text.describe(panel)
    assert not panel_text.describe(dialog)
    dialog.search.setText("other")
    assert row.isHidden()
    dialog.search.setText("unattached")
    assert not row.isHidden()
    panel._connection_error("ExpiredToken")
    assert panel._advisor is None and not dialog.isVisible()


@pytest.mark.parametrize("action", ["switch", "refresh", "close", "shutdown", "identity"])
def test_advisor_never_displays_stale_report(panel, monkeypatch, action):
    panel._on_overview(SAMPLE)
    jobs = []
    monkeypatch.setattr(
        mod, "run_in_thread", lambda work, done, *a, **kw: jobs.append((work, done))
    )
    calls = []

    def run(args, **kwargs):
        calls.append(args[0])
        if action == "identity" and len(calls) > 1 and args[0] == "sts":
            return json.dumps(dict(SAMPLE["identity"], Arn=f"arn:aws:iam::{ACCOUNT}:user/other")), 0
        return reply(args, **kwargs)

    monkeypatch.setattr(aws_cli, "run", run)
    panel._open_advisor()
    dialog = panel._advisor
    dialog.run.click()
    work, deliver = jobs[0]
    result = work()
    if action == "switch":
        panel._profile_combo.setCurrentText("work")
    elif action == "refresh":
        panel._refresh()
    elif action == "close":
        dialog.close()
    elif action == "shutdown":
        panel.shutdown()
    deliver(result)
    assert panel._advisor is None and not dialog.isVisible()
    assert not dialog.tables["idle"].topLevelItemCount()


def test_expand_and_restore_live_browser(panel, monkeypatch, qtbot):
    monkeypatch.setattr(aws_cli, "run", lambda *a, **kw: pytest.fail("Expanding must not refresh"))
    panel._on_overview(SAMPLE)
    panel._filter.setText("web-1")
    tree = panel._tree
    width = tree.columnWidth(0)
    panel._expand_btn.click()
    expanded = panel._expanded
    assert expanded.isVisible() and tree.window() is expanded
    assert panel._splitter.orientation() == Qt.Orientation.Horizontal
    assert tree.columnWidth(0) > width and panel._filter.text() == "web-1"
    assert "web-1" in panel_text.describe(panel)
    expanded.close()
    assert panel._expanded is None and panel._tree is tree and tree.isVisible()
    assert tree.columnWidth(0) == width and panel._splitter.orientation() == Qt.Orientation.Vertical
    assert panel._filter.text() == "web-1" and panel._identity == SAMPLE["identity"]
    panel._expand_btn.click()
    panel._connection_error("ExpiredToken")
    assert panel._recovery.isVisible() and "web-1" not in panel_text.describe(panel)
    panel._restore_btn.click()
    assert panel._expanded is None and panel._recovery.isVisible()


@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter])
def test_search_never_runs_another_report_or_refresh(panel, qtbot, monkeypatch, key):
    calls = []

    def run(args, **kwargs):
        calls.append(args[0])
        return reply(args, **kwargs)

    monkeypatch.setattr(aws_cli, "run", run)
    panel._on_overview(SAMPLE)
    panel._expand_btn.click()
    panel._advisor_btn.click()
    dialog = panel._advisor
    dialog.run.click()
    qtbot.waitUntil(lambda: not dialog.busy)
    assert calls == ["sts", "ce", "compute-optimizer", "cloudwatch", "sts"]
    # Any new worker is a failure, even if it hasn't reached the CLI yet.
    jobs = []
    monkeypatch.setattr(mod, "run_in_thread", lambda *a, **kw: jobs.append(kw["name"]))
    for search in (dialog.search, panel._filter):
        search.window().activateWindow()
        search.setFocus()
        qtbot.keyClicks(search, "web")
        qtbot.keyClick(search, key)
        assert search.text() == "web"
        assert panel._advisor is dialog and not dialog.busy
        assert not jobs
    panel._refresh_btn.click()
    assert jobs == ["aws-overview"]


@pytest.mark.parametrize("failure", ["expired", "changed", "service"])
@pytest.mark.parametrize("newer_check", [False, True])
def test_cancel_advisor_preserves_pending_auth_failure(panel, monkeypatch, failure, newer_check):
    jobs = []
    panel._on_overview(SAMPLE)
    monkeypatch.setattr(
        mod, "run_in_thread", lambda work, done, *a, **kw: jobs.append((work, done))
    )

    def run(args, **kw):
        if failure == "service" and args[0] == "sts":
            return reply(args, **kw)
        kw["before_launch"]()
        if failure == "changed":
            return json.dumps(dict(SAMPLE["identity"], Arn=f"arn:aws:iam::{ACCOUNT}:user/other")), 0
        return "Error: ExpiredToken", 1

    monkeypatch.setattr(aws_cli, "run", run)
    panel._open_advisor()
    dialog = panel._advisor
    dialog.run.click()
    work, deliver = jobs.pop()
    result = work()
    assert not panel._context.can_dispatch()
    dialog.close()
    if newer_check:
        panel._context.checks.confirmed(mod.next_request_order())
    deliver(result)
    assert panel._advisor is None
    assert panel._context.can_dispatch() == newer_check
    assert bool(panel._identity) == newer_check
    assert panel._recovery.isVisible() != newer_check
    assert ("web-1" in panel_text.describe(panel)) == newer_check


def test_activity_summary_distinguishes_missing_from_measured_zero():
    targets = aws_advisor._metric_targets({"lambda": [{"name": "a"}, {"name": "b"}]})
    results = [
        {"Id": "m0", "StatusCode": "Forbidden"},
        {"Id": "m1", "StatusCode": "Complete", "Values": []},
    ]
    section = aws_advisor._activity({"MetricDataResults": results}, targets)
    assert "0 with readings" in section.summary and "0 with zero activity" in section.summary
    assert "1 without data" in section.summary and "1 unavailable" in section.summary
    results.extend(
        [
            {"Id": "m2", "StatusCode": "Complete", "Values": [0]},
            {"Id": "m3", "StatusCode": "Complete", "Values": [3]},
            {"Id": "m4", "StatusCode": "PartialData", "Values": [0]},
        ]
    )
    mixed = aws_advisor._activity({"MetricDataResults": results}, targets * 3)
    assert "2 with readings" in mixed.summary and "1 with activity" in mixed.summary
    assert "1 with zero activity" in mixed.summary and "1 without data" in mixed.summary
    assert "3 unavailable" in mixed.summary
    assert all(row[2] != "Idle" for row in mixed.rows)


@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter])
def test_enter_in_expanded_region_starts_one_check_without_cancelling(
    panel, qtbot, monkeypatch, key
):
    from PyQt6.QtWidgets import QPushButton

    jobs = []
    monkeypatch.setattr(mod, "run_in_thread", lambda work, done, *a, **kw: jobs.append(kw["name"]))
    panel._on_overview(SAMPLE)
    panel._expand_resources()
    editor = panel._region_combo.lineEdit()
    editor.setFocus()
    editor.selectAll()
    qtbot.keyClicks(editor, "us-west-2")
    qtbot.keyClick(editor, key)
    assert panel._region == "us-west-2" and jobs == ["aws-overview"]
    assert panel._wait.timer.isActive() and panel._wait.cancel.isVisible()
    assert not any(
        b.isDefault() or b.autoDefault() for b in panel._browser.findChildren(QPushButton)
    )
    # Explicit cancellation must still work after the wait controls move.
    panel._wait.cancel.click()
    assert panel._recovery.title.text() == "Connection cancelled"
    assert not panel._wait.timer.isActive() and len(jobs) == 1
    panel._expanded.close()


def test_advisor_production_flag_tracks_live_account_without_refresh(panel, monkeypatch):
    jobs = []
    monkeypatch.setattr(
        mod, "run_in_thread", lambda work, done, *a, **kw: jobs.append((work, done))
    )
    monkeypatch.setattr(aws_cli, "run", reply)
    panel._on_overview(SAMPLE)
    panel._open_advisor()
    dialog = panel._advisor
    original = dialog.identity.text()
    color = dialog.identity.styleSheet()
    panel._update_connection_menu()
    panel._production_action.trigger()
    assert dialog.identity.text() == "PRODUCTION · " + original
    assert dialog.identity.styleSheet() != color and not jobs
    dialog.run.click()
    work, done = jobs.pop()
    panel._production_action.trigger()
    assert dialog.identity.text() == original and dialog.identity.styleSheet() == color
    done(work())
    assert dialog.identity.text() == original and not jobs
    assert dialog.tables["idle"].topLevelItemCount() == 1
    # Changes in another settings view are picked up on the next request.
    panel._preferences.setValue(panel._production_key(), True)
    dialog.run.click()
    assert dialog.identity.text() == "PRODUCTION · " + original
    assert "PRODUCTION" in panel._badge.text()
    work, done = jobs.pop()
    panel._preferences.setValue(panel._production_key(), False)
    done(work())
    assert dialog.identity.text() == original and not jobs
    dialog.close()
