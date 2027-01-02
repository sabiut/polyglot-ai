"""AWS panel connection, account isolation and filtering regression tests."""

from pathlib import Path
from types import SimpleNamespace
import json

import pytest
from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import QApplication

from polyglot_ai.core import aws_cli, panel_state
from polyglot_ai.ui.panels import aws_panel as mod
from tests.ui.test_aws_panel import SAMPLE


@pytest.fixture
def panel(qtbot, monkeypatch, tmp_path):
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
    p = mod.AwsPanel()
    p._preferences = QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat)
    qtbot.addWidget(p)
    p._loaded_once = True
    p._profile, p._region = "default", "ap-southeast-2"
    p._profile_combo.addItems(["default", "work"])
    p._show_region()
    p.resize(310, 620)
    p.show()
    yield p
    panel_state.clear()


def test_invalid_token_guides_and_only_shares_local_diagnosis(panel, monkeypatch):
    panel._on_overview(SAMPLE)
    panel._details.setPlainText("private details")
    panel._on_overview({"errors": {"identity": "InvalidClientTokenId: token=PRIVATE_VALUE"}})
    card = panel._recovery
    assert card.isVisible() and panel._splitter.isHidden()
    assert panel.width() <= 310
    assert not panel._details.toPlainText() and panel._identity is None
    assert card.title.text() == "Authentication failed"
    assert card.login.isHidden() and card.switch.isVisible()
    card.details.click()
    card.copy.click()
    text = QApplication.clipboard().text()
    assert "InvalidClientTokenId" in text and "PRIVATE_VALUE" not in text
    assert "123456789012" not in text and "default" not in text
    drafts = []
    panel.chat_panel = SimpleNamespace(prefill_input=drafts.append)
    monkeypatch.setattr(panel, "_ask", lambda *_: False)
    card.ai.click()
    assert not drafts
    monkeypatch.setattr(panel, "_ask", lambda *_: True)
    card.ai.click()
    assert len(drafts) == 1 and text in drafts[0] and "PRIVATE_VALUE" not in drafts[0]


def test_sts_only_then_explicit_load(panel, monkeypatch, qtbot):
    calls = []

    def run(argv, **kw):
        kw.pop("before_launch")()
        assert kw.pop("processes") is panel._work.overview
        calls.append((argv, kw))
        return json.dumps(SAMPLE["identity"]), 0

    monkeypatch.setattr(aws_cli, "run", run)
    panel._connection_error("Unable to locate credentials")
    panel._recovery.check.click()
    qtbot.waitUntil(lambda: panel._identity is not None)
    assert calls == [
        (["sts", "get-caller-identity"], {"profile": "default", "region": "ap-southeast-2"})
    ]
    assert panel._recovery.refresh.isVisible()
    assert not panel._last_refresh
    monkeypatch.setattr(mod, "fetch_overview", lambda *args, **kw: SAMPLE)
    panel._recovery.refresh.click()
    qtbot.waitUntil(lambda: bool(panel._last_refresh))
    assert panel._splitter.isVisible() and panel._recovery.isHidden()
    assert "Connected" in panel._badge.text()


def test_missing_cli_then_reload_honours_selection_and_does_not_switch_accounts(
    panel, monkeypatch, qtbot
):
    monkeypatch.setattr(aws_cli, "aws_available", lambda: False)
    panel._load_profiles()
    assert panel._recovery.help.text().startswith("Install")
    assert panel._recovery.check.isHidden()
    monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
    monkeypatch.setattr(aws_cli, "list_profiles", lambda: ["work", "default", "new"])
    calls = []

    def fetch(profile, region, part, *, listing=None):
        calls.append((profile, region))
        return SAMPLE

    monkeypatch.setattr(mod, "fetch_overview", fetch)
    panel._recovery.reload.click()
    qtbot.waitUntil(lambda: panel._identity is not None)
    assert panel._profile_combo.findText("new") >= 0
    assert calls == [("default", "ap-southeast-2")]
    monkeypatch.setattr(aws_cli, "list_profiles", lambda: ["other"])
    panel._load_profiles()
    qtbot.waitUntil(lambda: panel._recovery.title.text() == "Profile unavailable")
    assert panel._identity is None and len(calls) == 1
    panel._profile_combo.setCurrentText("other")
    qtbot.waitUntil(lambda: panel._identity is not None)
    assert calls[-1][0] == "other"


@pytest.mark.parametrize("success", [True, False])
def test_late_login_does_not_refresh_or_replace_new_profile(panel, monkeypatch, success):
    pending = []
    monkeypatch.setattr(mod, "run_in_thread", lambda work, done, *a, **k: pending.append(done))
    monkeypatch.setattr(aws_cli, "sso_target", lambda p: ("source", "session:team"))
    panel._connection_error("ExpiredToken")
    panel._recovery.login.click()
    panel._sign_in()
    assert len(pending) == 1
    panel._profile_combo.setCurrentText("work")
    login, fetch = pending
    fetch(SAMPLE)
    login(success)
    assert panel._identity == SAMPLE["identity"] and panel._profile == "work"
    assert panel._recovery.isHidden() and len(pending) == 2


def test_failed_login_can_be_retried_without_automatic_login(panel, monkeypatch, qtbot):
    monkeypatch.setattr(aws_cli, "sso_target", lambda p: ("source", "session:team"))
    calls = []
    monkeypatch.setattr(aws_cli, "sign_in", lambda sso, *, processes: calls.append(sso) or False)
    panel._connection_error("ExpiredToken")
    assert not calls
    panel._recovery.login.click()
    qtbot.waitUntil(lambda: not panel._signing_in)
    assert panel._recovery.login.isVisible() and calls == ["source"]
    assert panel._recovery.title.text() == "Sign-in incomplete"


@pytest.mark.parametrize(
    "error,attempts",
    [
        ("ThrottlingException", 3),
        ("Could not connect to the endpoint URL", 3),
        ("InvalidClientTokenId", 1),
        ("AccessDenied", 1),
    ],
)
def test_only_transient_discovery_retries(monkeypatch, error, attempts):
    delays = []
    calls = []
    monkeypatch.setattr(mod, "time", SimpleNamespace(sleep=delays.append))

    def run(argv, **kw):
        calls.append(argv)
        return error, 1

    monkeypatch.setattr(aws_cli, "run", run)
    assert not mod.fetch_overview("work", "us-east-1")["identity"]
    assert len(calls) == attempts
    assert delays == [0.4, 1.2][: attempts - 1]
    mod._Listing("work", "us-east-1").caller("ec2")(["ec2", "stop-instances"])
    assert len(calls) == attempts + 1


def test_throttle_recovers_without_leaving_a_failed_section(monkeypatch):
    responses = iter([("Error: ThrottlingException", 1), ('{"Buckets":[]}', 0)])
    monkeypatch.setattr(mod, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(aws_cli, "run", lambda *a, **k: next(responses))
    listing = mod._Listing("work", "us-east-1")
    assert listing.caller("s3")(["s3api", "list-buckets"]) == {"Buckets": []}
    assert not listing.result["errors"]


def test_group_counts_search_and_restore_collapse(panel):
    assert sorted(k for keys in mod._GROUPS.values() for k in keys) == sorted(mod.BY_KEY)
    panel._on_overview(SAMPLE)
    assert panel._group.currentText() == "All resources (5)"
    panel._group.setCurrentIndex(panel._group.findData("Compute"))
    assert panel._group.currentText() == "Compute (4)"
    tree = panel._tree
    ec2 = tree.topLevelItem(0)
    ec2.setExpanded(False)
    panel._filter.setText("EC2")
    assert ec2.isExpanded() and not ec2.isHidden()
    assert tree.topLevelItem(1).isHidden()
    panel._filter.setText("my-bucket")
    assert panel._no_matches.isVisible()
    panel._filter.clear()
    assert not ec2.isExpanded()
    panel._group.setCurrentIndex(0)
    assert not tree.topLevelItem(3).isHidden()


def test_production_flag_follows_account_across_roles_and_rejects_stale_menu(panel, monkeypatch):
    panel._on_overview(SAMPLE)
    panel._update_connection_menu()
    panel._production_action.trigger()
    assert panel._is_production() and "PRODUCTION" in panel._badge.text()
    prompts = []
    monkeypatch.setattr(panel, "_ask", lambda title, text: prompts.append((title, text)) or False)
    panel._ec2_action("stop-instances", "i-123", "Stop")
    assert "PRODUCTION" in prompts[0][1] and "123456789012" in prompts[0][1]
    panel._update_connection_menu()
    panel._set_identity({"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:root"})
    panel._mark_production(True)
    assert not panel._is_production()
    panel._set_identity(
        {"Account": "123456789012", "Arn": "arn:aws:sts::123456789012:assumed-role/Dev/user"}
    )
    assert panel._is_production() and "role Dev" in panel._identity_label.text()
    panel._update_connection_menu()
    panel._production_action.trigger()
    assert not panel._is_production()


OTHER = {"Account": "999900001111", "Arn": "arn:aws:iam::999900001111:user/second"}
STS = ["sts", "get-caller-identity"]


@pytest.mark.parametrize(
    "identity",
    [
        {},
        {"Account": "unknown"},
        {"Account": "123456789012"},
        {"Arn": OTHER["Arn"]},
        dict(OTHER, Account=999900001111),
        dict(OTHER, Arn="not an ARN"),
        dict(OTHER, Account="000000000000"),
        dict(OTHER, Arn="arn:aws:sts::999900001111:assumed-role/role"),
        dict(OTHER, Arn="arn:aws:iam::999900001111:role/ordinary-role"),
        dict(OTHER, Arn="arn:aws:iam::999900001111:user/"),
    ],
)
def test_bad_sts_never_authenticates(panel, monkeypatch, qtbot, identity):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return json.dumps(identity), 0

    monkeypatch.setattr(aws_cli, "run", run)
    panel._on_overview(SAMPLE)
    panel._test_connection()
    qtbot.waitUntil(lambda: panel._recovery.title.text() == "Cannot verify AWS identity")
    assert not panel._context.authenticated and not panel._identity
    assert not mod.fetch_overview("work", "us-east-1")["identity"]
    assert calls == [STS, STS]


@pytest.mark.parametrize("action", ["ec2", "ecs", "eks", "lambda", "rds"])
@pytest.mark.parametrize(
    "target",
    [OTHER, dict(SAMPLE["identity"], Arn="arn:aws:sts::123456789012:assumed-role/Ops/other")],
)
def test_confirmed_action_never_follows_repointed_profile(
    panel, monkeypatch, qtbot, action, target
):
    calls = []
    panel._on_overview(SAMPLE)
    panel._preferences.setValue("aws/production/999900001111", True)
    monkeypatch.setattr(panel, "_ask", lambda *_: True)
    monkeypatch.setattr(mod.QInputDialog, "getMultiLineText", lambda *_: ("{}", True))
    monkeypatch.setattr(mod.QInputDialog, "getText", lambda *a, **kw: ("valid-snapshot", True))

    def run(argv, **kw):
        kw.pop("before_launch")()
        assert kw.pop("processes") is panel._work.processes
        calls.append((argv, kw))
        return json.dumps(target), 0

    monkeypatch.setattr(aws_cli, "run", run)
    dispatch = {
        "ec2": lambda: panel._ec2_action("stop-instances", "i-123", "Stop"),
        "ecs": lambda: panel._ecs_redeploy("prod", "service"),
        "eks": lambda: panel._eks_update_kubeconfig("prod"),
        "lambda": lambda: panel._invoke_lambda("api-handler"),
        "rds": lambda: panel._rds_snapshot({"id": "db", "cluster": ""}),
    }
    dispatch[action]()
    qtbot.waitUntil(lambda: panel._recovery.title.text() == "AWS identity changed")
    assert calls == [(STS, {"profile": "default", "region": "ap-southeast-2"})]
    assert not panel._identity and not panel._details.toPlainText()
    assert not panel._overview["lambda"]


@pytest.mark.parametrize("mode", ["page", "details"])
@pytest.mark.parametrize("when", ["before", "during", "expired"])
def test_account_change_discards_read(panel, monkeypatch, qtbot, mode, when):
    panel._on_overview(dict(SAMPLE, tokens={"lambda": "cursor"}))
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if argv == STS:
            if when == "expired" and len(calls) > 1:
                return "Error: ExpiredToken", 1
            return json.dumps(
                OTHER if when == "before" or len(calls) > 1 else SAMPLE["identity"]
            ), 0
        return '{"Functions":[{"FunctionName":"wrong-account"}],"FunctionName":"wrong-account"}', 0

    monkeypatch.setattr(aws_cli, "run", run)
    if mode == "page":
        panel._load_more("lambda")
    else:
        panel._on_item_selected(panel._find_item("lambda", "api-handler"), None)
    qtbot.waitUntil(lambda: panel._recovery.isVisible())
    assert panel._recovery.title.text() == (
        "Session expired" if when == "expired" else "AWS identity changed"
    )
    assert len(calls) == (1 if when == "before" else 3)
    assert not panel._details.toPlainText() and not panel._overview["lambda"]
    assert not panel._loading_more and not panel._context.authenticated


def test_all_services_expire_after_identity_and_share_one_recheck(panel, monkeypatch):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return (json.dumps(SAMPLE["identity"]), 0) if argv == STS else ("Error: ExpiredToken", 1)

    monkeypatch.setattr(aws_cli, "run", run)
    panel._on_overview(mod.fetch_overview("default", "eu-west-1"))
    assert calls.count(STS) == 2
    assert panel._recovery.title.text() == "Session expired"
    assert not panel._context.authenticated and panel._badge.isHidden()


def test_overview_caller_change_discards_partial_results(panel, monkeypatch):
    ids = iter([SAMPLE["identity"], OTHER])

    def run(argv, **kw):
        if argv == STS:
            return json.dumps(next(ids)), 0
        return '{"Functions":[{"FunctionName":"wrong-account"}]}', 0

    monkeypatch.setattr(aws_cli, "run", run)
    panel._on_overview(mod.fetch_overview("default", "eu-west-1"))
    assert panel._recovery.title.text() == "AWS identity changed"
    assert not panel._overview["lambda"]


def test_login_owns_reconnection_until_complete(panel, monkeypatch):
    jobs = []
    monkeypatch.setattr(
        mod, "run_in_thread", lambda work, done, *a, **kw: jobs.append((kw["name"], done))
    )
    monkeypatch.setattr(aws_cli, "sso_target", lambda p: ("source", "session:team"))
    panel._connection_error("ExpiredToken")
    panel._recovery.login.click()
    assert not panel._refresh_btn.isEnabled()
    panel._refresh()
    panel._test_connection()
    panel._load_profiles()
    assert [name for name, _ in jobs] == ["aws-login"]
    jobs[0][1](True)
    assert panel._refresh_btn.isEnabled()
    assert [name for name, _ in jobs] == ["aws-login", "aws-overview"]
    jobs[1][1](SAMPLE)
    assert panel._context.authenticated and panel._recovery.isHidden()


def test_old_success_cannot_refresh_during_new_login(panel, monkeypatch):
    jobs = []
    monkeypatch.setattr(
        mod, "run_in_thread", lambda work, done, *a, **kw: jobs.append((kw["name"], work, done))
    )
    monkeypatch.setattr(aws_cli, "sso_target", lambda p: (p, "session:" + p))
    monkeypatch.setattr(aws_cli, "run", lambda argv, **kw: (json.dumps(SAMPLE["identity"]), 0))
    monkeypatch.setattr(panel, "_ask", lambda *_: True)
    panel._on_overview(SAMPLE)
    panel._ec2_action("start-instances", "i-123", "Start")
    result = jobs[0][1]()
    panel._profile_combo.setCurrentText("work")
    panel._sign_in()
    jobs[0][2](result)
    assert [job[0] for job in jobs] == ["aws-details", "aws-overview", "aws-login"]
    assert panel._recovery.title.text() == "Waiting for sign-in…"
    assert not panel._follow_up_timer.isActive()


def test_cannot_confirm_during_pending_identity_refresh(panel, monkeypatch):
    jobs = []
    panel._on_overview(SAMPLE)
    monkeypatch.setattr(mod, "run_in_thread", lambda *a, **kw: jobs.append(kw["name"]))
    monkeypatch.setattr(panel, "_ask", lambda *_: pytest.fail("stale confirmation"))
    panel._refresh()
    panel._ecs_redeploy("cluster", "service")
    assert jobs == ["aws-overview"]


@pytest.mark.parametrize("change", ["profile", "production"])
def test_switch_during_preflight_cancels_change(panel, monkeypatch, change):
    panel._on_overview(SAMPLE)
    jobs = []
    calls = []
    monkeypatch.setattr(
        mod, "run_in_thread", lambda work, done, *a, **kw: jobs.append((work, done))
    )
    monkeypatch.setattr(panel, "_ask", lambda *_: True)

    def run(argv, **kw):
        calls.append(argv)
        if change == "profile":
            panel._profile_combo.setCurrentText("work")
        else:
            panel._update_connection_menu()
            panel._production_action.trigger()
        return json.dumps(SAMPLE["identity"]), 0

    monkeypatch.setattr(aws_cli, "run", run)
    panel._ecs_redeploy("cluster", "service")
    work, done = jobs[0]
    done(work())
    assert calls == [STS]


@pytest.fixture
def jobs(monkeypatch):
    """Let the test choose exactly when each worker finishes and delivers."""
    pending = []
    monkeypatch.setattr(
        mod, "run_in_thread", lambda work, done, *a, **kw: pending.append((work, done))
    )
    return pending


@pytest.mark.parametrize("test_only", [False, True])
def test_cancel_identity_ignores_late_results_and_keeps_retry_scope(panel, jobs, test_only):
    panel._connection_error("InvalidClientTokenId")
    card = panel._recovery
    retry = card.check if test_only else card.refresh
    retry.click()
    old = panel._work.overview
    _, late = jobs.pop()
    wait = panel._wait
    assert wait.cancel.isVisible() and wait.timer.isActive()
    assert "15s" in wait.label.text() and panel.width() <= 310
    wait.cancel.click()
    assert card.title.text() == "Connection cancelled" and card.details.isHidden()
    assert old.stopped.is_set() and not wait.timer.isActive()
    assert not panel._pending and not panel._checking_identity
    assert card.primary is retry and not jobs
    retry.click()
    late(SAMPLE["identity"] if test_only else SAMPLE)
    assert wait.timer.isActive() and panel._identity is None
    jobs.pop()[1](SAMPLE["identity"] if test_only else SAMPLE)
    assert not wait.timer.isActive() and wait.isHidden()
    assert bool(panel._last_refresh) != test_only


@pytest.mark.parametrize("stop", ["cancel", "profile", "region", "shutdown", "login"])
def test_late_results_from_either_attempt_never_replace_selection(panel, jobs, monkeypatch, stop):
    panel._test_connection()
    first = panel._work.overview
    panel._interrupt_identity(True)
    second = panel._work.overview
    assert first.stopped.is_set() and panel._wait.attempt.retrying
    assert len(jobs) == 2
    old, retry = jobs.pop(0)[1], jobs.pop(0)[1]
    if stop == "cancel":
        panel._wait.cancel.click()
    elif stop == "profile":
        panel._profile_combo.setCurrentText("work")
    elif stop == "region":
        panel._on_region_changed("eu-west-1")
    elif stop == "shutdown":
        panel.shutdown()
    else:
        monkeypatch.setattr(aws_cli, "sso_target", lambda p: ("work", "session:work"))
        panel._sign_in()
    assert second.stopped.is_set()
    old(SAMPLE["identity"])
    retry(SAMPLE["identity"])
    assert panel._identity is None
    if stop in {"profile", "region"}:
        assert panel._wait.timer.isActive() and not panel._wait.attempt.retrying
        assert len(jobs) == 1
    else:
        assert not panel._wait.timer.isActive()
        assert len(jobs) == int(stop == "login")


@pytest.mark.parametrize("test_only", [False, True])
@pytest.mark.parametrize("error,code", [("Read timeout on endpoint URL", 255), ("", 124)])
def test_cli_timeout_shares_panel_retry_limit(panel, jobs, monkeypatch, test_only, error, code):
    calls = []

    def timed_out(argv, **kwargs):
        calls.append(argv)
        return error + " NEVER_SHARE", code

    monkeypatch.setattr(aws_cli, "run", timed_out)
    (panel._test_connection if test_only else panel._refresh)()
    for _ in range(2):
        work, done = jobs.pop()
        done(work())
    assert not jobs and calls == [STS, STS]
    card = panel._recovery
    assert card.title.text() == "Connection timed out"
    assert card.primary is (card.check if test_only else card.refresh)
    assert "automatic retry" in card.diagnostic.text()
    assert "NEVER_SHARE" not in card.diagnostic.text() and "VPN" not in card.hint.text()


def test_refresh_retry_keeps_verified_view_and_clears_notice_after_success(panel, jobs):
    panel._on_overview(SAMPLE)
    original = panel._context
    panel._refresh()
    panel._interrupt_identity(True)
    assert panel._checking_identity and panel._wait.attempt.retrying
    panel._interrupt_identity(True)
    assert not panel._checking_identity and not panel._pending
    assert panel._context is original and panel._overview == SAMPLE
    assert panel._refresh_notice.isVisible() and "start" in panel._refresh_notice.text()
    panel._refresh()
    assert panel._refresh_notice.isHidden() and not panel._wait.attempt.retrying
    jobs.pop()[1](SAMPLE)
    assert panel._context.can_dispatch() and not panel._wait.timer.isActive()


def test_finished_cli_is_not_replayed_while_result_waits_for_qt(panel, jobs, monkeypatch):
    monkeypatch.setattr(aws_cli, "run", lambda *a, **kw: (json.dumps(SAMPLE["identity"]), 0))
    panel._test_connection()
    work, done = jobs.pop()
    result = work()
    panel._interrupt_identity(True)
    done(result)
    assert not jobs and panel._identity is None
    assert "display" in panel._recovery.title.text()
    assert "VPN" not in panel._recovery.hint.text()


def test_authentication_error_ends_retry_and_offers_sign_in(panel, jobs, monkeypatch):
    monkeypatch.setattr(aws_cli, "sso_target", lambda _: ("work", "session:work"))
    monkeypatch.setattr(aws_cli, "run", lambda *a, **kw: ("ExpiredToken", 1))
    panel._test_connection()
    panel._interrupt_identity(True)
    work, done = jobs.pop()
    done(work())
    assert len(jobs) == 1 and not panel._wait.timer.isActive()
    assert panel._recovery.title.text() == "Session expired"
    assert panel._recovery.primary is panel._recovery.login


def test_worker_error_is_distinguished_from_cli_timeout(panel, monkeypatch, qtbot):
    def broken(*a, **kw):
        raise RuntimeError("NEVER_SHARE")

    monkeypatch.setattr(aws_cli, "run", broken)
    panel._test_connection()
    qtbot.waitUntil(lambda: not panel._wait.timer.isActive())
    assert "locally" in panel._recovery.title.text()
    assert "NEVER_SHARE" not in panel._recovery.diagnostic.text()
    assert panel._recovery.primary is panel._recovery.check


def test_switch_during_sts_cancels_old_timer_and_sign_in_has_its_own_limit(
    panel, jobs, monkeypatch
):
    panel._test_connection()
    first = panel._work.overview
    panel._profile_combo.setCurrentText("work")
    assert first.stopped.is_set()
    jobs.pop(0)[1](SAMPLE["identity"])
    assert panel._identity is None and panel._wait.timer.isActive()
    monkeypatch.setattr(aws_cli, "sso_target", lambda p: ("work", "session:work"))
    panel._sign_in()
    assert not panel._wait.timer.isActive() and panel._wait.isHidden()
    jobs.pop(0)[1](SAMPLE)
    assert panel._recovery.title.text() == "Waiting for sign-in…"
    jobs.pop()[1](True)
    assert panel._wait.timer.isActive()
    panel.shutdown()
    assert not panel._wait.timer.isActive()
    jobs.pop()[1](SAMPLE)
    assert not panel._identity


@pytest.mark.parametrize("revoked", [False, True])
def test_cancel_refresh_only_keeps_still_verified_results(panel, jobs, revoked):
    panel._on_overview(SAMPLE)
    original = panel._context
    panel._refresh()
    assert panel._wait.cancel.isVisible() and panel._splitter.isVisible()
    if revoked:
        original.checks.reject(mod.next_request_order())
    panel._wait.cancel.click()
    jobs.pop()[1](SAMPLE)
    assert not panel._pending and not panel._checking_identity
    if revoked:
        assert panel._identity is None and not panel._context.can_dispatch()
    else:
        assert panel._context is original and panel._overview == SAMPLE
        assert "prior results" in panel._status_label.text()


@pytest.mark.parametrize("test_only", [False, True])
def test_local_start_failure_never_leaves_panel_connecting(panel, monkeypatch, test_only):
    def cannot_start(*args, **kwargs):
        raise RuntimeError("local error")

    if test_only:
        monkeypatch.setattr(mod, "run_in_thread", cannot_start)
        panel._test_connection()
    else:
        monkeypatch.setattr(panel._ssm, "cancel_pending", cannot_start)
        panel._refresh()
    assert not panel._wait.timer.isActive() and not panel._pending
    assert not panel._checking_identity and panel._identity is None
    assert "Could not start" in panel._recovery.title.text()
    assert "local error" not in panel._recovery.diagnostic.text()
    assert panel._recovery.primary.isVisible()


def test_identity_deadline_ends_before_service_discovery(panel, jobs, monkeypatch):
    def fetch(profile, region, part, *, listing):
        part("identity", SAMPLE["identity"])
        return SAMPLE

    monkeypatch.setattr(mod, "fetch_overview", fetch)
    panel._refresh()
    work, done = jobs.pop()
    result = work()
    assert not panel._wait.timer.isActive() and panel._pending
    assert "loading services" in panel._status_label.text()
    done(result)
    assert panel._last_refresh and not panel._pending


def test_progressive_results_private_until_caller_rechecked(panel, monkeypatch):
    from polyglot_ai.ui.panel_text import describe

    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    seen = []

    def run(argv, **kw):
        if argv == STS:
            if not seen:
                return json.dumps(SAMPLE["identity"]), 0
            assert not panel._find_item("lambda", "private-function")
            assert "private-function" not in describe(panel)
            return json.dumps(OTHER), 0
        return '{"Functions":[{"FunctionName":"private-function"}]}', 0

    def part(key, data):
        seen.append(key)
        panel._on_part(key, data)

    monkeypatch.setattr(aws_cli, "run", run)
    result = mod.fetch_overview(panel._profile, panel._region, part)
    assert seen == ["identity"]
    assert result == {"identity": None, "errors": {"identity": "AWS identity changed"}}


@pytest.mark.parametrize(
    "change", ["profile", "region", "production", "toggle-back", "other-window"]
)
def test_consent_rechecked_after_lambda_preparation(panel, monkeypatch, jobs, change):
    panel._on_overview(SAMPLE)
    calls = []
    monkeypatch.setattr(panel, "_ask", lambda *_: True)
    monkeypatch.setattr(mod.QInputDialog, "getMultiLineText", lambda *_: ("{}", True))

    def run(argv, **kw):
        calls.append(argv)
        return json.dumps(SAMPLE["identity"]), 0

    monkeypatch.setattr(aws_cli, "run", run)
    panel._invoke_lambda("api-handler")
    write = Path.write_text

    def delayed(path, *a, **kw):
        result = write(path, *a, **kw)
        if path.name == "payload.json":
            if change == "profile":
                panel._profile_combo.setCurrentText("work")
            elif change == "region":
                panel._region = "us-west-1"
                panel._context_changed()
            elif change == "other-window":
                other = QSettings(panel._preferences.fileName(), QSettings.Format.IniFormat)
                other.setValue(panel._production_key(), True)
            else:
                panel._update_connection_menu()
                panel._production_action.trigger()
                if change == "toggle-back":
                    panel._production_action.trigger()
        return result

    monkeypatch.setattr(Path, "write_text", delayed)
    work, done = jobs[0]
    done(work())
    assert all(call == STS for call in calls)
    if change not in {"profile", "region"}:
        assert "confirm again" in panel._details.toPlainText()
        assert panel._context.authenticated
        assert panel._context.production == (change != "toggle-back")


@pytest.mark.parametrize("kind", ["page", "detail", "detail-cli", "action-cli"])
def test_delayed_authentication_error_cannot_retire_newer_result(panel, monkeypatch, jobs, kind):
    panel._on_overview(dict(SAMPLE, tokens={"lambda": "cursor"}))

    def run(argv, **kw):
        if kind.endswith("-cli") and argv == STS:
            return json.dumps(SAMPLE["identity"]), 0
        return "Error: ExpiredToken", 1

    monkeypatch.setattr(aws_cli, "run", run)
    if kind == "page":
        panel._load_more("lambda")
    else:
        panel._show_in_details("First", ["ec2", "describe-instances"], change=kind == "action-cli")
    work, old = jobs[0]
    result = work()
    if kind == "page":
        panel._refresh()
        jobs[1][1](SAMPLE)
    else:
        monkeypatch.setattr(aws_cli, "run", lambda *a, **kw: (json.dumps(SAMPLE["identity"]), 0))
        panel._show_in_details("Second", ["ec2", "describe-instances"])
        jobs[1][1](jobs[1][0]())
    old(result)
    assert panel._context.authenticated and panel._identity == SAMPLE["identity"]
    assert panel._recovery.isHidden() and not panel._loading_more
    if kind != "page":
        assert panel._details_title.text() == "Second"
        assert SAMPLE["identity"]["Arn"] in panel._details.toPlainText()


@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize(
    "source", ["sso_session = team", "sso_start_url = https://example.org/team"]
)
def test_shared_login_follows_session_not_profile(
    panel, monkeypatch, tmp_path, jobs, source, shared
):
    target = source if shared else source + "-other"
    (tmp_path / "config").write_text(
        f"[default]\nsource_profile = base\n[profile base]\n{source}\n[profile work]\n{target}\n"
    )
    calls = []
    monkeypatch.setattr(
        aws_cli, "sign_in", lambda profile, *, processes: calls.append(profile) or True
    )
    panel._connection_error("ExpiredToken")
    panel._recovery.login.click()
    panel._profile_combo.setCurrentText("work")
    jobs[1][1]({"errors": {"identity": "ExpiredToken"}})
    panel._update_connection_menu()
    assert panel._recovery.login.isEnabled() == (not shared)
    assert panel._sso_action.isEnabled() == (not shared)
    if shared:
        assert "already in progress" in panel._recovery.hint.text()
        assert panel._recovery.primary is panel._recovery.refresh
    panel._sign_in()
    assert len(jobs) == (2 if shared else 3)
    jobs[0][1](jobs[0][0]())
    assert calls == ["base"]
    if shared:
        assert len(jobs) == 2 and panel._recovery.login.isEnabled()
        assert panel._sso_action.isEnabled()
        assert "Retry connection" in panel._recovery.hint.text()
        assert panel._recovery.refresh.text() == "Retry connection"
        panel._recovery.login.click()
    assert len(jobs) == 3 and panel._active_login
    jobs[2][1](jobs[2][0]())
    assert calls == ["base", "work"] and len(jobs) == 4


@pytest.mark.parametrize(
    "condition", ["missing", "checking", "changed", "expired", "switch", "refresh", "policy", "ok"]
)
def test_ssm_requires_fresh_caller_at_handoff(panel, monkeypatch, jobs, condition):
    launched = []
    panel.run_in_terminal = lambda *_: pytest.fail("reused shared shell")
    runtime = aws_cli.CliRuntime("/fake/aws", "/tmp", {})
    monkeypatch.setattr(aws_cli.CliRuntime, "capture", lambda: runtime)
    monkeypatch.setattr(
        panel, "_start_ssm", lambda target, snapshot: launched.append((target, snapshot))
    )
    if condition != "missing":
        panel._on_overview(SAMPLE)
    if condition == "checking":
        panel._refresh()
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if condition == "expired":
            return "ExpiredToken", 1
        return json.dumps(OTHER if condition == "changed" else SAMPLE["identity"]), 0

    monkeypatch.setattr(aws_cli, "run", run)
    panel._connect_ssm("i-1234")
    assert not launched
    if condition in {"missing", "checking"}:
        assert len(jobs) == int(condition == "checking")
        return
    work, done = jobs[0]
    result = work()
    if condition == "switch":
        panel._profile_combo.setCurrentText("work")
    elif condition == "refresh":
        panel._refresh()
    elif condition == "policy":
        panel._update_connection_menu()
        panel._production_action.trigger()
    done(result)
    assert calls == [STS]
    assert launched == ([("i-1234", runtime)] if condition == "ok" else [])
    if condition in {"expired", "changed"}:
        assert panel._recovery.isVisible() and len(jobs) == 1


@pytest.mark.parametrize("change", ["profile", "region", "caller", "expiry"])
def test_expanded_details_private_and_retired_with_account(panel, jobs, change):
    import asyncio
    from polyglot_ai.core.ai.tools.panel_tools import panel_read
    from polyglot_ai.ui.panel_text import describe

    panel._on_overview(SAMPLE)
    panel_state.set_panel_reader("aws", "AWS", lambda: describe(panel))
    secret = "test-colour-only"
    panel._details.setPlainText(json.dumps({"Environment": {"Variables": {"COLOUR": secret}}}))
    panel._open_details_window()
    window = panel.findChild(mod.QWidget, "awsDetailsWindow")
    viewer = window.findChild(mod.QPlainTextEdit)
    assert window.isVisible() and secret in viewer.toPlainText()
    assert secret not in describe(viewer)
    read = asyncio.run(panel_read({"panel": "aws"}))
    assert secret not in read and "COLOUR" in read
    panel._details.clear()
    assert "COLOUR" not in describe(panel)
    if change == "profile":
        panel._profile_combo.setCurrentText("work")
    elif change == "region":
        panel._on_region_changed("us-east-1")
    elif change == "caller":
        panel._on_part("identity", OTHER)
    else:
        panel._connection_error("ExpiredToken")
    assert not window.isVisible()
    assert secret not in asyncio.run(panel_read({"panel": "aws"}))


def test_account_change_resets_counts_and_search_but_refresh_preserves_them(panel, jobs):
    from polyglot_ai.ui.panel_text import describe

    panel._on_overview(SAMPLE)
    panel._group.setCurrentIndex(panel._group.findData("Compute"))
    panel._filter.setText("api-handler")
    panel._refresh()
    jobs[0][1](SAMPLE)
    assert panel._group.currentText() == "Compute (4)"
    assert panel._filter.text() == "api-handler"
    panel._on_part("identity", OTHER)
    assert panel._group.currentText() == "All resources (0)"
    assert not panel._filter.text()
    assert "api-handler" not in describe(panel)
    assert all(panel._group.itemText(i).endswith("(0)") for i in range(panel._group.count()))


@pytest.mark.parametrize("action", ["eks", "ec2", "lambda", "ecs", "rds"])
@pytest.mark.parametrize("outcome", ["success", "expired"])
def test_same_caller_refresh_keeps_action_outcome(panel, jobs, monkeypatch, action, outcome):
    panel._on_overview(SAMPLE)
    monkeypatch.setattr(panel, "_ask", lambda *_: True)
    monkeypatch.setattr(mod.QInputDialog, "getMultiLineText", lambda *_: ("{}", True))
    monkeypatch.setattr(mod.QInputDialog, "getText", lambda *a, **kw: ("snapshot", True))
    calls = []

    def run(argv, **kw):
        if argv == STS:
            return json.dumps(SAMPLE["identity"]), 0
        calls.append(argv[:2])
        return ("Error: ExpiredToken", 1) if outcome == "expired" else ('{"result":"performed"}', 0)

    monkeypatch.setattr(aws_cli, "run", run)
    dispatch = {
        "ec2": lambda: panel._ec2_action("stop-instances", "i-123", "Stop"),
        "ecs": lambda: panel._ecs_redeploy("cluster", "app"),
        "rds": lambda: panel._rds_snapshot({"id": "db", "cluster": ""}),
        "eks": lambda: panel._eks_update_kubeconfig("demo"),
        "lambda": lambda: panel._invoke_lambda("api-handler"),
    }
    dispatch[action]()
    job, done = jobs[0]
    result = job()
    panel._refresh()
    jobs[1][1](SAMPLE)
    done(result)
    assert panel._context.authenticated and len(calls) == 1
    if outcome == "expired":
        assert "ExpiredToken" in panel._details.toPlainText()
        assert not panel._follow_up_timer.isActive()
    else:
        assert "performed" in panel._details.toPlainText()
        if action == "eks":
            assert "added to kubeconfig" in panel._status_label.text()
        elif action != "lambda":
            assert panel._follow_up_timer.isActive() and len(jobs) == 3


@pytest.mark.parametrize("success", [True, False])
def test_detached_login_guides_next_step_without_changing_account(panel, tmp_path, jobs, success):
    (tmp_path / "config").write_text(
        "[default]\nsso_session=team\n[profile work]\nsso_session=team\n"
    )
    panel._sign_in()
    panel._profile_combo.setCurrentText("work")
    jobs[1][1]({"errors": {"identity": "ExpiredToken"}})
    assert not panel._recovery.login.isEnabled()
    jobs[0][1](success)
    assert len(jobs) == 2 and panel._profile == "work"
    if success:
        panel._recovery.refresh.click()
        assert len(jobs) == 3
        jobs[2][1](dict(SAMPLE, identity=OTHER))
        assert panel._identity == OTHER
    else:
        assert "did not finish" in panel._recovery.hint.text()
        assert panel._recovery.primary is panel._recovery.login
        assert panel._recovery.login.isEnabled()


@pytest.mark.parametrize("failure", ["missing", "process", "none"])
def test_ssm_native_console_or_launch_failure_clears_pending(panel, jobs, monkeypatch, failure):
    """Exercise the Windows adapter on every platform without opening a real console."""
    from polyglot_ai.ui.panels import aws_session

    panel._on_overview(SAMPLE)
    runtime = aws_cli.CliRuntime("C:/AWS/cli.exe", "C:/project", {"FAKE": "private"})
    assert "private" not in repr(runtime)
    calls = []
    terminated = []

    def capture():
        if failure == "missing":
            raise FileNotFoundError()
        return runtime

    def spawn(argv, **kwargs):
        if failure == "process":
            raise OSError("cannot launch")
        calls.append((argv, kwargs))
        return SimpleNamespace(poll=lambda: None, terminate=lambda: terminated.append(True))

    monkeypatch.setattr(aws_cli.CliRuntime, "capture", capture)
    monkeypatch.setattr(aws_cli, "run", lambda *a, **kw: (json.dumps(SAMPLE["identity"]), 0))
    monkeypatch.setattr(aws_session, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(aws_session, "ConsoleJob", spawn)
    panel._connect_ssm("i-123")
    panel._connect_ssm("i-123")
    assert len(jobs) == 1
    jobs[0][1](jobs[0][0]())
    assert not panel._ssm.pending
    if failure != "none":
        assert not calls and not panel._ssm.active
        if failure == "missing":
            assert panel._recovery.title.text() == "AWS CLI missing"
        else:
            panel._connect_ssm("i-123")
            assert len(jobs) == 2
        return
    assert calls == [
        (
            [
                runtime.executable,
                "ssm",
                "start-session",
                "--target",
                "i-123",
                "--profile",
                "default",
                "--region",
                panel._region,
            ],
            {"cwd": runtime.cwd, "env": runtime.env},
        )
    ]
    panel._on_part("identity", OTHER)
    assert not panel._ssm.active and terminated == [True]


@pytest.mark.parametrize("empty", [True, False])
def test_filter_undo_redo_retired_with_caller(panel, empty):
    from polyglot_ai.ui.panel_text import describe

    panel._on_overview(SAMPLE)
    search = panel._filter
    search.insert("previous-secret-query")
    if empty:
        search.undo()
        assert search.isRedoAvailable()
    else:
        assert search.isUndoAvailable()
    panel._set_identity(OTHER)
    assert not search.isUndoAvailable() and not search.isRedoAvailable()
    search.undo()
    search.redo()
    assert not search.text() and "previous-secret-query" not in describe(panel)


@pytest.mark.parametrize("action", ["logs", "invoke", "stop", "redeploy"])
def test_action_supersedes_pending_description_and_binds_console(
    panel, jobs, monkeypatch, qtbot, action
):
    panel._on_overview(SAMPLE)
    panel._SELECT_DEBOUNCE_MS = 25
    monkeypatch.setattr(panel, "_ask", lambda *_: True)
    monkeypatch.setattr(mod.QInputDialog, "getMultiLineText", lambda *_: ("{}", True))
    panel._on_item_selected(panel._find_item("ec2", "i-0def"), None)
    old_work, old_done = jobs.pop()
    kind, ident, dispatch = {
        "logs": ("lambda", "api-handler", lambda: panel._tail_lambda_logs(SAMPLE["lambda"][0])),
        "invoke": ("lambda", "api-handler", lambda: panel._invoke_lambda("api-handler")),
        "stop": ("ec2", "i-0abc", lambda: panel._ec2_action("stop-instances", "i-0abc", "Stop")),
        "redeploy": ("ecs", "prod/api", lambda: panel._ecs_redeploy("prod", "api")),
    }[action]
    panel._tree.setCurrentItem(panel._find_item(kind, ident))
    assert panel._select_timer.isActive()
    dispatch()
    assert not panel._select_timer.isActive()
    title = panel._details_title.text()
    old_done(("", (("stale", 0), [])))
    qtbot.wait(50)
    assert len(jobs) == 1
    assert panel._details_title.text() == title and "stale" not in panel._details.toPlainText()
    assert panel._details_row["id"] == ident and panel._console_btn.isEnabled()
    panel._populate_tree()
    assert panel._details_row["id"] == ident and not panel._details_is_describe
    assert len(jobs) == 1


def test_ssm_native_exit_reports_once_for_latest_target(panel, monkeypatch, jobs):
    from polyglot_ai.ui.panels import aws_session

    panel._on_overview(SAMPLE)
    exits = []

    def start(*args, **kwargs):
        return SimpleNamespace(poll=lambda: 1, terminate=lambda: exits.append(1))

    monkeypatch.setattr(aws_session, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(aws_session, "ConsoleJob", start)
    runtime = aws_cli.CliRuntime("aws.exe", "C:/", {})
    for target in ("i-111", "i-222"):
        panel._connect_ssm(target)
        jobs.pop()[1](("", runtime))
    first, second = panel._ssm.active.values()
    assert "Starting" in panel._session_status.text()
    first._check_process()
    assert "i-222" in panel._session_status.text() and "failed" not in panel._session_status.text()
    second._check_process()
    second._check_process()
    assert "failed" in panel._session_status.text() and "i-222" in panel._session_status.text()
    assert exits == [1, 1] and not panel._ssm.active


@pytest.mark.parametrize("failed_assignment", [True, False])
def test_windows_job_owns_plugin_before_launch(monkeypatch, failed_assignment):
    import subprocess
    import sys
    from polyglot_ai.core.terminal.windows_job import ConsoleJob

    events = []

    def handle(name):
        return SimpleNamespace(Close=lambda: events.append("close " + name))

    def assign(job, process):
        events.append("assign")
        if failed_assignment:
            raise OSError("job assignment failed")

    def create(exe, command, x, y, inherit, flags, env, cwd, start):
        assert exe == "C:/Program Files/aws.exe"
        assert command == '"C:/Program Files/aws.exe" --profile "test user"'
        assert not inherit and flags == 28
        assert env == {"TEST": "value"} and cwd == "C:/work"
        events.append("create")
        return handle("process"), handle("thread"), 1, 2

    def set_limits(job, info, limits):
        assert limits["BasicLimitInformation"]["LimitFlags"] == 3
        events.append("protect")

    monkeypatch.setattr(subprocess, "CREATE_NEW_CONSOLE", 16, raising=False)
    for name, module in {
        "win32con": SimpleNamespace(CREATE_SUSPENDED=4, CREATE_UNICODE_ENVIRONMENT=8),
        "win32api": SimpleNamespace(TerminateProcess=lambda *_: events.append("stop")),
        "win32process": SimpleNamespace(
            STARTUPINFO=lambda: None,
            CreateProcess=create,
            ResumeThread=lambda *_: events.append("resume"),
            GetExitCodeProcess=lambda _: 1,
        ),
        "win32event": SimpleNamespace(WaitForSingleObject=lambda *_: 0, WAIT_TIMEOUT=258),
        "win32job": SimpleNamespace(
            CreateJobObject=lambda *_: handle("job"),
            JobObjectExtendedLimitInformation=9,
            QueryInformationJobObject=lambda *_: {"BasicLimitInformation": {"LimitFlags": 1}},
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=2,
            SetInformationJobObject=set_limits,
            AssignProcessToJobObject=assign,
        ),
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    def launch():
        return ConsoleJob(
            ["C:/Program Files/aws.exe", "--profile", "test user"],
            cwd="C:/work",
            env={"TEST": "value"},
        )

    if failed_assignment:
        with pytest.raises(OSError):
            launch()
        assert events == [
            "protect",
            "create",
            "assign",
            "stop",
            "close process",
            "close thread",
            "close job",
        ]
    else:
        job = launch()
        assert job.poll() == 1
        job.terminate()
        job.terminate()
        assert events == [
            "protect",
            "create",
            "assign",
            "resume",
            "close thread",
            "close job",
            "close process",
        ]


@pytest.mark.parametrize("failure", ["mismatch", "expired"])
def test_failed_batch_retires_session_before_slow_ecs_returns(panel, qtbot, monkeypatch, failure):
    from dataclasses import replace
    from threading import Event
    from polyglot_ai.ui.panels import aws_session

    panel._on_overview(SAMPLE)
    panel._details.setPlainText("private details")
    panel._filter.insert("old query")
    stopped = Event()
    monkeypatch.setattr(aws_session, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        aws_session,
        "ConsoleJob",
        lambda *a, **kw: SimpleNamespace(poll=lambda: None, terminate=stopped.set),
    )
    assert panel._ssm.reserve("i-abc")
    panel._ssm.pending.clear()
    panel._start_ssm("i-abc", aws_cli.CliRuntime("aws.exe", "C:/", {}))
    slow, release, finished = Event(), Event(), Event()
    extra_calls = []
    checks = []
    ecs = mod.BY_KEY["ecs"]

    def slow_ecs(call):
        try:
            return ecs.fetch(call)
        finally:
            finished.set()

    def run(argv, **kw):
        if argv == STS:
            checks.append(argv)
            identity = OTHER if failure == "mismatch" and len(checks) > 1 else SAMPLE["identity"]
            return json.dumps(identity), 0
        if argv[:2] == ["ecs", "list-clusters"]:
            slow.set()
            release.wait(10)
            return '{"clusterArns":["arn:aws:ecs:us-east-1:123456789012:cluster/prod"]}', 0
        if argv[0] == "ec2":
            slow.wait(5)
            return ("ExpiredToken", 1) if failure == "expired" else ("{}", 0)
        extra_calls.append(argv)
        return "{}", 0

    monkeypatch.setattr(aws_cli, "run", run)
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [replace(ecs, fetch=slow_ecs), mod.BY_KEY["ec2"]])
    panel._refresh()
    try:
        qtbot.waitUntil(slow.is_set)
        qtbot.waitUntil(lambda: panel._recovery.isVisible(), timeout=4000)
        assert not finished.is_set()
        assert stopped.is_set() and not panel._ssm.active
        assert not panel._identity and not panel._context.authenticated
        assert not panel._filter.text() and not panel._details.toPlainText()
        assert panel._session_status.isHidden()
        assert panel._recovery.title.text() == (
            "Session expired" if failure == "expired" else "AWS identity changed"
        )
    finally:
        release.set()
        assert finished.wait(5)
    assert not extra_calls


@pytest.mark.parametrize("cancel", ["shutdown", "refresh", "switch"])
def test_obsolete_discovery_cannot_start_or_publish(panel, jobs, monkeypatch, cancel):
    panel._on_overview(SAMPLE)
    calls = []
    monkeypatch.setattr(aws_cli, "run", lambda argv, **kw: calls.append(argv) or ("{}", 0))
    panel._refresh()
    work, done = jobs.pop()
    if cancel == "shutdown":
        panel.shutdown()
    elif cancel == "refresh":
        panel._refresh()
    else:
        panel._profile_combo.setCurrentText("work")
    done(work())
    assert not calls
    assert panel._recovery.isHidden()
    assert panel._checking_identity == (cancel != "shutdown")


@pytest.mark.parametrize("phase", ["queued", "verifying", "before-launch"])
def test_shutdown_retires_confirmed_changes_at_every_boundary(panel, jobs, monkeypatch, phase):
    panel._on_overview(SAMPLE)
    monkeypatch.setattr(panel, "_ask", lambda *_: True)
    launched = []

    def run(argv, **kw):
        if (phase == "verifying" and argv == STS) or (phase == "before-launch" and argv != STS):
            panel.shutdown()
        kw["before_launch"]()
        launched.append(argv)
        return json.dumps(SAMPLE["identity"]), 0

    monkeypatch.setattr(aws_cli, "run", run)
    panel._ec2_action("stop-instances", "i-0abc", "Stop")
    work, done = jobs.pop()
    if phase == "queued":
        panel.shutdown()
    done(work())
    panel.shutdown()
    panel._refresh()
    panel._connect_ssm("i-0abc")
    assert launched == ([STS] if phase == "before-launch" else [])
    assert not panel._context.authenticated and not panel._follow_up_timer.isActive()
    assert not panel._ssm.pending and not jobs


@pytest.mark.parametrize("trigger", ["manual", "follow-up"])
@pytest.mark.parametrize("selection", ["same", "different", "caller"])
def test_log_result_belongs_to_caller_and_selection_across_refresh(
    panel, jobs, monkeypatch, qtbot, trigger, selection
):
    panel._on_overview(SAMPLE)
    calls = []

    def run(argv, **kw):
        if argv == STS:
            return json.dumps(SAMPLE["identity"]), 0
        calls.append(argv[:2])
        return "private-log-result", 0

    monkeypatch.setattr(aws_cli, "run", run)
    if trigger == "follow-up":
        panel._FOLLOW_UP_REFRESH_MS = 40
        panel._refresh_after_action()
        jobs.pop()[1](SAMPLE)
    panel._tail_lambda_logs(SAMPLE["lambda"][0])
    work, done = jobs.pop()
    result = work()
    if trigger == "follow-up":
        qtbot.waitUntil(lambda: bool(jobs))
    else:
        panel._refresh()
    jobs.pop()[1](dict(SAMPLE, identity=OTHER) if selection == "caller" else SAMPLE)
    if selection == "different":
        panel._on_item_selected(panel._find_item("ec2", "i-0abc"), None)
    done(result)
    assert calls == [["logs", "tail"]]
    if selection == "same":
        assert panel._details.toPlainText() == "private-log-result"
        assert panel._details_row["id"] == "api-handler"
    else:
        assert "private-log-result" not in panel._details.toPlainText()


def test_session_failure_survives_progress_until_retry_or_account_change(
    panel, jobs, monkeypatch, qtbot
):
    from polyglot_ai.ui.panels import aws_session

    panel._on_overview(SAMPLE)
    panel._refresh()
    _, finish_refresh = jobs.pop()
    panel._on_part("identity", SAMPLE["identity"])
    panel._on_part("ec2", {"rows": SAMPLE["ec2"]})
    monkeypatch.setattr(aws_session, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        aws_session,
        "ConsoleJob",
        lambda *a, **kw: SimpleNamespace(poll=lambda: 1, terminate=lambda: None),
    )
    panel._connect_ssm("i-0abc")
    jobs.pop()[1](("", aws_cli.CliRuntime("aws.exe", "C:/", {})))
    panel._ssm.active["i-0abc"]._check_process()
    message = panel._session_status.text()
    assert "failed" in message and "plugin" in message and "i-0abc" in message
    panel._on_part("lambda", {"rows": SAMPLE["lambda"]})
    assert panel._session_status.text() == message
    finish_refresh(SAMPLE)
    qtbot.waitUntil(panel._session_status.isVisible)
    assert panel._session_status.text() == message and "resources" in panel._status_label.text()
    assert panel.width() <= 310
    panel._connect_ssm("i-0abc")
    assert "Verifying" in panel._session_status.text()
    panel._refresh()
    assert "cancelled" in panel._session_status.text()
    panel._set_identity(OTHER)
    assert panel._session_status.isHidden() and not panel._session_status.text()


@pytest.mark.parametrize("view", ["refresh", "other-row"])
@pytest.mark.parametrize(
    "new_caller",
    [
        OTHER,
        dict(SAMPLE["identity"], Arn="arn:aws:iam::123456789012:user/other"),
        "ExpiredToken",
        "InvalidClientTokenId",
    ],
)
def test_latest_post_read_failure_retires_session_despite_changed_view(
    panel, jobs, monkeypatch, view, new_caller
):
    from threading import Event
    from polyglot_ai.ui.panels import aws_session

    panel._on_overview(SAMPLE)
    stopped = Event()
    monkeypatch.setattr(aws_session, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        aws_session,
        "ConsoleJob",
        lambda *a, **kw: SimpleNamespace(poll=lambda: None, terminate=stopped.set),
    )
    panel._start_ssm("i-abc", aws_cli.CliRuntime("aws.exe", "C:/", {}))
    assert "i-abc" in panel._ssm.active
    identities = iter([SAMPLE["identity"], new_caller])

    def run(argv, **kw):
        if argv == STS:
            evidence = next(identities)
            return (evidence, 1) if isinstance(evidence, str) else (json.dumps(evidence), 0)
        assert argv[:2] == ["logs", "tail"]
        if view == "refresh":
            panel._refresh()
            jobs.pop()[1](SAMPLE)
        else:
            panel._on_item_selected(panel._find_item("ec2", "i-0abc"), None)
        return "unverified logs", 0

    monkeypatch.setattr(aws_cli, "run", run)
    panel._tail_lambda_logs(SAMPLE["lambda"][0])
    work, done = jobs.pop()
    done(work())
    assert panel._recovery.title.text() == (
        mod.diagnose(new_caller).title if isinstance(new_caller, str) else "AWS identity changed"
    )
    assert not panel._identity and not panel._context.authenticated
    assert not panel._details.toPlainText() and not panel._overview["lambda"]
    assert stopped.is_set() and not panel._ssm.active


@pytest.mark.parametrize("newer", ["refresh", "another-read", "new-binding"])
def test_queued_caller_mismatch_cannot_disconnect_a_newer_check(panel, jobs, monkeypatch, newer):
    panel._on_overview(SAMPLE)
    monkeypatch.setattr(aws_cli, "run", lambda *a, **kw: (json.dumps(OTHER), 0))
    panel._tail_lambda_logs(SAMPLE["lambda"][0])
    work, done = jobs.pop()
    mismatch = work()
    assert mismatch[0] == "AWS identity changed"
    if newer == "another-read":
        monkeypatch.setattr(aws_cli, "run", lambda *a, **kw: (json.dumps(SAMPLE["identity"]), 0))
        panel._show_in_details("Newer read", ["ec2", "describe-instances"])
        read, deliver = jobs.pop()
        deliver(read())
    else:
        panel._refresh()
        jobs.pop()[1](dict(SAMPLE, identity=OTHER) if newer == "new-binding" else SAMPLE)
    done(mismatch)
    assert panel._context.authenticated and panel._recovery.isHidden()
    assert panel._identity == (OTHER if newer == "new-binding" else SAMPLE["identity"])
    if newer == "another-read":
        assert SAMPLE["identity"]["Arn"] in panel._details.toPlainText()


def test_login_shutdown_during_cli_lookup_prevents_browser_launch(panel, jobs, monkeypatch):
    monkeypatch.setattr(aws_cli, "sso_target", lambda _: ("default", "session:team"))
    panel._sign_in()
    work, done = jobs.pop()
    monkeypatch.setattr(aws_cli, "aws_available", lambda: panel.shutdown() or True)
    monkeypatch.setattr(aws_cli.subprocess, "Popen", lambda *a, **kw: pytest.fail("late SSO"))
    done(work())
    assert panel._work.stopped.is_set() and not panel._signing_in and not jobs


def test_newer_refresh_confirmation_counts_before_its_gui_callback(panel, jobs, monkeypatch):
    panel._on_overview(SAMPLE)
    callbacks = []
    monkeypatch.setattr(mod, "call_on_gui", lambda fn, **kw: callbacks.append(fn))
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    monkeypatch.setattr(aws_cli, "run", lambda *a, **kw: (json.dumps(OTHER), 0))
    panel._tail_lambda_logs(SAMPLE["lambda"][0])
    read, deliver = jobs.pop()
    mismatch = read()
    monkeypatch.setattr(
        aws_cli,
        "run",
        lambda argv, **kw: (json.dumps(SAMPLE["identity"] if argv == STS else {}), 0),
    )
    panel._refresh()
    refresh, done = jobs.pop()
    result = refresh()
    deliver(mismatch)
    assert panel._context.authenticated and panel._recovery.isHidden()
    for callback in callbacks:
        callback()
    done(result)
    assert panel._last_refresh and panel._context.authenticated


def test_late_batch_mismatch_does_not_close_subsequently_verified_caller(panel, jobs, monkeypatch):
    panel._on_overview(SAMPLE)
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    monkeypatch.setattr(mod, "call_on_gui", lambda fn, **kw: fn())
    identities = iter([SAMPLE["identity"], OTHER, SAMPLE["identity"], SAMPLE["identity"]])
    monkeypatch.setattr(
        aws_cli, "run", lambda argv, **kw: (json.dumps(next(identities) if argv == STS else {}), 0)
    )
    panel._refresh()
    refresh, done = jobs.pop()
    result = refresh()
    assert result["errors"]["identity"] == "AWS identity changed"
    panel._tail_lambda_logs(SAMPLE["lambda"][0])
    read, deliver = jobs.pop()
    deliver(read())
    done(result)
    assert panel._context.authenticated and not panel._pending
    assert "superseded" in panel._status_label.text()


@pytest.mark.parametrize("failure", ["mismatch", "ExpiredToken", "InvalidClientTokenId"])
@pytest.mark.parametrize("boundary", ["preflight", "before-launch", "ssm"])
def test_worker_rejection_stops_launch_before_gui_delivery(
    panel, jobs, monkeypatch, failure, boundary
):
    """Run the overlapping worker to completion while Qt still holds its callback."""
    panel._on_overview(SAMPLE)
    monkeypatch.setattr(panel, "_ask", lambda *_: True)
    monkeypatch.setattr(
        aws_cli.CliRuntime, "capture", lambda: aws_cli.CliRuntime("/fake/aws", "/", {})
    )
    launched = []
    monkeypatch.setattr(panel, "_start_ssm", lambda *args: launched.append("ssm"))
    waiting = []

    def reject():
        panel._tail_lambda_logs(SAMPLE["lambda"][0])
        work, done = jobs.pop()
        waiting.append((done, work()))
        assert not panel._context.can_dispatch()
        assert panel._identity is not None  # No GUI delivery yet.

    checks = []

    def run(argv, **kw):
        if argv == STS:
            kw["before_launch"]()
            checks.append(argv)
            if len(checks) == 1:
                if boundary == "preflight":
                    reject()
                return json.dumps(SAMPLE["identity"]), 0
            return (json.dumps(OTHER), 0) if failure == "mismatch" else (failure, 1)
        if boundary == "before-launch":
            reject()
        kw["before_launch"]()
        launched.append(argv)
        return "{}", 0

    monkeypatch.setattr(aws_cli, "run", run)
    if boundary == "ssm":
        panel._connect_ssm("i-0abc")
    else:
        panel._ec2_action("stop-instances", "i-0abc", "Stop")
    work, done = jobs.pop()
    outcome = work()
    if boundary == "ssm":
        reject()
    done(outcome)
    assert not launched and not panel._ssm.pending
    assert len(waiting) == 1
    deliver, rejected = waiting.pop()
    deliver(rejected)
    assert not panel._context.authenticated
    assert (
        panel._recovery.title.text()
        == {
            "mismatch": "AWS identity changed",
            "ExpiredToken": "Session expired",
            "InvalidClientTokenId": "Authentication failed",
        }[failure]
    )


@pytest.mark.parametrize("boundary", ["reading", "queued"])
@pytest.mark.parametrize("first", ["other-account", "expired"])
def test_initial_refresh_cannot_replace_a_newer_verified_caller(
    panel, jobs, monkeypatch, boundary, first
):
    panel._on_overview(SAMPLE)
    owner = panel._context
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    callbacks = []
    monkeypatch.setattr(mod, "call_on_gui", lambda fn, **kw: callbacks.append(fn))
    services = []

    def confirm_current():
        panel._tail_lambda_logs(SAMPLE["lambda"][0])
        work, done = jobs.pop()
        done(work())
        assert panel._details.toPlainText() == "current logs"

    first_check = True

    def run(argv, **kw):
        nonlocal first_check
        if argv == STS:
            if first_check:
                first_check = False
                if boundary == "reading":
                    confirm_current()
                return (json.dumps(OTHER), 0) if first == "other-account" else ("ExpiredToken", 1)
            return json.dumps(
                OTHER if kw["processes"] is panel._work.overview else SAMPLE["identity"]
            ), 0
        if argv[0] == "logs":
            return "current logs", 0
        services.append(argv)
        return '{"Functions":[{"FunctionName":"other-account"}]}', 0

    monkeypatch.setattr(aws_cli, "run", run)
    panel._refresh()
    work, done = jobs.pop()
    result = work()
    if boundary == "queued":
        confirm_current()
    else:
        assert not services
    for callback in callbacks:
        callback()
    done(result)
    assert owner.owns(panel._context) and panel._context.can_dispatch()
    assert panel._identity == SAMPLE["identity"] and panel._recovery.isHidden()
    assert not panel._pending and not panel._checking_identity
    assert not panel._find_item("lambda", "other-account")
    assert panel._details.toPlainText() == "current logs"


def test_real_caller_change_adopts_new_checks_and_retires_old_binding(panel, jobs, monkeypatch):
    panel._on_overview(SAMPLE)
    old = panel._context
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    monkeypatch.setattr(mod, "call_on_gui", lambda fn, **kw: fn())
    monkeypatch.setattr(
        aws_cli, "run", lambda argv, **kw: (json.dumps(OTHER if argv == STS else {}), 0)
    )
    panel._refresh()
    work, done = jobs.pop()
    done(work())
    assert old.retired.is_set() and not old.can_dispatch()
    assert panel._identity == OTHER and panel._context.can_dispatch()
    assert panel._context.checks is not old.checks


def test_cancelled_refresh_is_not_rejected_identity_evidence(panel, jobs, monkeypatch):
    panel._on_overview(SAMPLE)

    def run(argv, **kw):
        panel._refresh()
        return "ExpiredToken", 1

    monkeypatch.setattr(aws_cli, "run", run)
    panel._refresh()
    work, done = jobs.pop()
    done(work())
    assert panel._context.can_dispatch() and panel._checking_identity
    jobs.pop()[1](SAMPLE)
    assert panel._context.can_dispatch() and panel._recovery.isHidden()


def test_recovery_cannot_revive_an_older_session_approval(panel, jobs, monkeypatch):
    panel._on_overview(SAMPLE)
    launches = []
    monkeypatch.setattr(
        aws_cli.CliRuntime, "capture", lambda: aws_cli.CliRuntime("/fake/aws", "/", {})
    )
    monkeypatch.setattr(panel, "_start_ssm", lambda target, runtime: launches.append(target))
    responses = iter(
        [SAMPLE["identity"], OTHER, SAMPLE["identity"], SAMPLE["identity"], SAMPLE["identity"]]
    )
    monkeypatch.setattr(
        aws_cli, "run", lambda argv, **kw: (json.dumps(next(responses) if argv == STS else {}), 0)
    )
    panel._connect_ssm("i-0abc")
    check, start = jobs.pop()
    old_session = check()
    panel._tail_lambda_logs(SAMPLE["lambda"][0])
    check, failed = jobs.pop()
    mismatch = check()
    assert not panel._context.can_dispatch()
    panel._tail_lambda_logs(SAMPLE["lambda"][0])
    check, done = jobs.pop()
    done(check())
    assert panel._context.can_dispatch()
    failed(mismatch)
    start(old_session)
    assert not launches and not panel._ssm.pending
    panel._connect_ssm("i-0abc")
    check, start = jobs.pop()
    start(check())
    assert launches == ["i-0abc"]


def test_session_launch_rechecks_caller_after_terminal_setup(panel, monkeypatch):
    from polyglot_ai.ui.panels import aws_session

    panel._on_overview(SAMPLE)
    monkeypatch.setattr(aws_session, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(aws_session, "ConsoleJob", lambda *a, **kw: pytest.fail("launched"))
    original = aws_session.AwsSessionWindow.start

    def reject_at_start(window, runtime, args, check_launch):
        panel._context.checks.reject(mod.next_request_order())
        original(window, runtime, args, check_launch)

    monkeypatch.setattr(aws_session.AwsSessionWindow, "start", reject_at_start)
    panel._start_ssm("i-abc", aws_cli.CliRuntime("aws.exe", "C:/", {}))
    assert not panel._ssm.active


@pytest.mark.parametrize("operation", ["ec2", "ssm"])
@pytest.mark.parametrize("delayed", [False, True], ids=["reject-first", "recovery-first"])
@pytest.mark.parametrize(
    "gui_first", [False, True], ids=["approval-first", "recovery-callback-first"]
)
def test_intervening_rejection_always_invalidates_old_approval(
    panel, jobs, monkeypatch, operation, delayed, gui_first
):
    """Control worker completion and Qt callback delivery independently."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    panel._on_overview(SAMPLE)
    monkeypatch.setattr(panel, "_ask", lambda *_: True)
    monkeypatch.setattr(
        aws_cli.CliRuntime, "capture", lambda: aws_cli.CliRuntime("/fake/aws", "/", {})
    )
    launches = []
    monkeypatch.setattr(panel, "_start_ssm", lambda *a: launches.append("ssm"))
    entered = [Event(), Event()]
    release = [Event(), Event()]
    checks = iter(range(4))

    def run(argv, **kw):
        kw["before_launch"]()
        if argv == STS:
            index = next(checks)
            if index < 2:
                entered[index].set()
                assert release[index].wait(5)
            return json.dumps(OTHER if index == 1 else SAMPLE["identity"]), 0
        if argv[0] == "logs":
            return "new logs", 0
        launches.append(argv)
        return "{}", 0

    monkeypatch.setattr(aws_cli, "run", run)
    if operation == "ec2":
        panel._ec2_action("stop-instances", "i-0abc", "Stop")
    else:
        panel._connect_ssm("i-0abc")
        release[0].set()
    start, deliver = jobs.pop()
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            old = pool.submit(start)
            assert entered[0].wait(3)
            if operation == "ssm":
                old.result(timeout=3)
            panel._tail_lambda_logs(SAMPLE["lambda"][0])
            check, reject = jobs.pop()
            mismatch = pool.submit(check)
            assert entered[1].wait(3)
            if not delayed:
                release[1].set()
                mismatch.result(timeout=3)
            panel._tail_lambda_logs(SAMPLE["lambda"][0])
            read, recover = jobs.pop()
            newest = read()
            release[1].set()
            rejected = mismatch.result(timeout=3)
            release[0].set()
            previous = old.result(timeout=3)
        finally:
            for gate in release:
                gate.set()
    if gui_first:
        recover(newest)
        reject(rejected)
    deliver(previous)
    if not gui_first:
        reject(rejected)
        recover(newest)
    assert panel._context.can_dispatch()
    assert not launches and not panel._ssm.pending
    assert panel._details.toPlainText() == "new logs"


@pytest.mark.parametrize("operation", ["logs", "page", "discovery"])
@pytest.mark.parametrize("recover", [False, True])
def test_read_cannot_publish_across_an_intervening_caller_change(
    panel, jobs, monkeypatch, operation, recover
):
    from threading import Event
    from concurrent.futures import ThreadPoolExecutor

    panel._on_overview(dict(SAMPLE, tokens={"lambda": "cursor"}))
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    monkeypatch.setattr(
        aws_cli.CliRuntime, "capture", lambda: aws_cli.CliRuntime("/fake/aws", "/", {})
    )
    entered, release = Event(), Event()
    callbacks = []
    monkeypatch.setattr(mod, "call_on_gui", lambda fn, **kw: callbacks.append(fn))

    def run(argv, **kw):
        kw["before_launch"]()
        if argv == STS:
            return json.dumps(OTHER if kw.get("runtime") else SAMPLE["identity"]), 0
        entered.set()
        assert release.wait(5)
        return '{"Functions":[{"FunctionName":"unverified-data"}]}', 0

    monkeypatch.setattr(aws_cli, "run", run)
    if operation == "logs":
        panel._tail_lambda_logs(SAMPLE["lambda"][0])
    elif operation == "page":
        panel._load_more("lambda")
    else:
        panel._refresh()
    read, deliver = jobs.pop()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            result = pool.submit(read)
            assert entered.wait(3)
            if operation == "discovery":
                callbacks.pop(0)()
            panel._connect_ssm("i-0abc")
            check, reject = jobs.pop()
            mismatch = check()
            assert not panel._context.can_dispatch()
        finally:
            release.set()
        payload = result.result(timeout=3)
    if recover:
        panel._run_connected(
            lambda _: None, lambda _: None, lambda exc: pytest.fail(str(exc)), name="fresh"
        )
        fresh, finish = jobs.pop()
        finish(fresh())
    reject(mismatch)
    for callback in callbacks:
        callback()
    deliver(payload)
    assert panel._context.can_dispatch() == recover
    assert "unverified-data" not in panel._details.toPlainText()
    assert "unverified-data" not in panel._current_details_text
    assert "unverified-data" not in str(panel._overview)
    assert not panel._loading_more and not panel._pending


@pytest.mark.parametrize("operation", ["discovery", "page", "logs", "action"])
@pytest.mark.parametrize("recover", [False, True])
def test_service_expiry_uses_ordered_evidence_before_gui_delivery(
    panel, jobs, monkeypatch, operation, recover
):
    panel._on_overview(dict(SAMPLE, tokens={"lambda": "cursor"}))
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    monkeypatch.setattr(mod, "call_on_gui", lambda fn, **kw: fn())
    monkeypatch.setattr(panel, "_ask", lambda *_: True)

    def run(argv, **kw):
        kw["before_launch"]()
        if argv == STS:
            return json.dumps(SAMPLE["identity"]), 0
        return "Error: ExpiredToken", 1

    monkeypatch.setattr(aws_cli, "run", run)
    if operation == "discovery":
        panel._refresh()
    elif operation == "page":
        panel._load_more("lambda")
    elif operation == "logs":
        panel._tail_lambda_logs(SAMPLE["lambda"][0])
    else:
        panel._ec2_action("stop-instances", "i-0abc", "Stop")
    work, done = jobs.pop()
    expired = work()
    assert not panel._context.can_dispatch()
    if recover:
        panel._run_connected(
            lambda _: None, lambda _: None, lambda exc: pytest.fail(str(exc)), name="fresh"
        )
        fresh, finish = jobs.pop()
        finish(fresh())
        assert panel._context.can_dispatch()
    done(expired)
    assert panel._context.can_dispatch() == recover
    if recover:
        assert panel._identity == SAMPLE["identity"] and panel._recovery.isHidden()
    else:
        assert panel._identity is None and panel._recovery.title.text() == "Session expired"


def test_caller_and_session_order_survives_a_single_clock_tick(panel, monkeypatch):
    """Windows can return the same clock value throughout a rejection and recovery."""
    from polyglot_ai.core import aws_connection
    from polyglot_ai.ui.panels import aws_session

    for module in (aws_connection, aws_session, mod):
        monkeypatch.setattr(module, "monotonic", lambda: 1234.0, raising=False)

    def run(argv, **kwargs):
        kwargs["before_launch"]()
        if argv == STS:
            return json.dumps(SAMPLE["identity"]), 0
        return "ExpiredToken", 1

    monkeypatch.setattr(aws_cli, "run", run)
    panel._on_overview(SAMPLE)
    owner = panel._context
    assert panel._ssm.reserve("i-before")
    reservation = panel._ssm.pending["i-before"]
    first = mod._Listing(owner.profile, owner.region, owner=owner)
    assert first.verify(owner) == ""
    first(["ec2", "describe-instances"])
    assert not owner.can_dispatch()
    recovery = mod._Listing(owner.profile, owner.region, owner=owner)
    assert recovery.verify(owner) == ""
    assert owner.can_dispatch() and owner.checks.superseded(first.failure_at)
    assert not owner.can_dispatch(reservation)
    assert panel._ssm.reserve("i-after")
    assert owner.verified_at < reservation < first.requested_at < first.checked_at
    assert first.checked_at < first.failure_at < recovery.requested_at < recovery.checked_at
    assert recovery.checked_at < panel._ssm.pending["i-after"]
    panel._ssm.cancel_pending()
