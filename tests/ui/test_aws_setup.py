"""Profile setup from the AWS panel, using only temporary files and fake credentials."""

import json
import os
import sys

import pytest

from PyQt6.QtWidgets import QMessageBox

from polyglot_ai.core import aws_cli, panel_state
from polyglot_ai.ui import panel_text
from polyglot_ai.ui.panels import aws_panel as mod
from polyglot_ai.ui.panels.aws_setup import CONSOLE, KEYS, SSO, METHODS, setup_arguments
from tests.ui.test_aws_panel import SAMPLE

REAL_RUN = aws_cli.run


@pytest.fixture
def local(tmp_path, monkeypatch):
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "config"
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    return config


@pytest.fixture
def panel(local, qtbot, monkeypatch):
    monkeypatch.setattr(aws_cli, "aws_available", lambda: True)
    monkeypatch.setattr(
        aws_cli.CliRuntime,
        "capture",
        lambda: aws_cli.CliRuntime("fake-aws", str(local.parent), dict(os.environ)),
    )
    monkeypatch.setattr(aws_cli.CliRuntime, "version", lambda self: (2, 35, 11))

    def unexpected(*a, **kw):
        raise AssertionError("Unexpected AWS request")

    monkeypatch.setattr(aws_cli, "run", unexpected)
    p = mod.AwsPanel()
    qtbot.addWidget(p)
    p.resize(310, 600)
    p.show()
    qtbot.waitUntil(lambda: p._recovery.title.text() == "Connect to AWS")
    yield p
    p.shutdown()
    panel_state.clear()


@pytest.fixture
def launches(monkeypatch):
    started = []

    def start(window, runtime, args, check_launch):
        check_launch()
        started.append((window, args))

    monkeypatch.setattr(mod.AwsSetupWindow, "start", start)
    return started


def choose(panel, qtbot, method, name):
    panel._recovery.setup[method].click()
    dialog = panel._profile_dialog
    qtbot.waitUntil(lambda: dialog.checked)
    assert dialog.method.currentData() == method
    dialog.profile.setEditText(name)
    assert dialog.submit.isEnabled()
    dialog.submit.click()


def test_welcome_has_three_methods_and_handles_missing_cli(panel, monkeypatch):
    card = panel._recovery
    assert panel.width() <= 310
    assert all(button.isVisible() for button in card.setup.values())
    assert (
        card.primary is card.setup[CONSOLE] and card.check.isVisible() and card.reload.isVisible()
    )
    assert card.details.isHidden() and panel._wait.isHidden()
    monkeypatch.setattr(aws_cli, "aws_available", lambda: False)
    card.reload.click()
    assert card.title.text() == "AWS CLI missing" and card.help.isVisible()
    assert all(button.isHidden() for button in card.setup.values())


@pytest.mark.parametrize(
    "method,version,enabled",
    [
        (CONSOLE, (2, 31, 99), False),
        (CONSOLE, (2, 32, 0), True),
        (CONSOLE, None, False),
        (SSO, (1, 32, 1), False),
        (SSO, (2, 12, 0), True),
        (KEYS, (1, 20, 0), True),
    ],
)
def test_cli_version_gates_only_unsupported_choices(
    panel, qtbot, monkeypatch, method, version, enabled
):
    monkeypatch.setattr(aws_cli.CliRuntime, "version", lambda self: version)
    panel._recovery.setup[method].click()
    dialog = panel._profile_dialog
    qtbot.waitUntil(lambda: dialog.checked)
    assert dialog.submit.isEnabled() == enabled
    assert dialog.warning.isHidden() == enabled
    dialog.method.setCurrentText(KEYS.label)
    assert dialog.submit.isEnabled()
    dialog.reject()
    assert panel._profile_dialog is None and panel._setup_terminal is None


@pytest.mark.parametrize(
    "name", ["", "--debug", "-p", "x\n[profile prod]", "a; echo bad", "x]", "$(echo)", "../work"]
)
def test_bad_profile_never_reaches_cli(name):
    with pytest.raises(ValueError):
        setup_arguments(KEYS, name)


@pytest.mark.parametrize("method", METHODS)
def test_setup_uses_one_profile_and_does_not_allow_overlapping_commands(
    panel, qtbot, launches, method
):
    choose(panel, qtbot, method, "team dev")
    window, args = launches[0]
    assert args == [*method.command, "--profile", "team dev"]
    assert window.property("excludeFromPanelRead")
    assert panel._recovery.cancel_setup.isVisible() and not panel._refresh_btn.isEnabled()
    panel._open_setup()
    panel._load_profiles()
    panel._refresh()
    panel._test_connection()
    assert not panel._profile_dialog and panel._setup_terminal is window
    panel._recovery.cancel_setup.click()
    assert panel._setup_terminal is None and panel._refresh_btn.isEnabled()
    assert panel._recovery.title.text() == "Setup cancelled"
    window.completed.emit("success")
    assert not panel._identity and not panel._active_login


@pytest.mark.parametrize("source", ["config", "credentials"])
def test_must_confirm_before_replacing_profile(panel, local, qtbot, launches, source, monkeypatch):
    if source == "config":
        local.write_text('[profile "team dev"]\nregion=eu-west-1\n')
    else:
        (local.parent / "credentials").write_text("[team dev]\naws_access_key_id=fake\n")
    answers = iter([QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes])

    def confirm(*args):
        assert "team dev" in args[2] and args[-1] == QMessageBox.StandardButton.No
        return next(answers)

    monkeypatch.setattr(QMessageBox, "question", confirm)
    choose(panel, qtbot, KEYS, "team dev")
    assert not launches and panel._profile_dialog.isVisible()
    panel._profile_dialog.submit.click()
    assert len(launches) == 1


def test_unreadable_configuration_cannot_be_treated_as_new(panel, local, launches, qtbot):
    local.write_text("[invalid config\n")
    choose(panel, qtbot, KEYS, "dev")
    assert not launches and "Unable to check" in panel._profile_dialog.warning.text()


def test_collision_at_launch_blocks_write(panel, local, qtbot, monkeypatch):
    def changed(window, runtime, args, check_launch):
        local.write_text("[profile dev]\n")
        check_launch()
        pytest.fail("newly created profile overwritten")

    monkeypatch.setattr(mod.AwsSetupWindow, "start", changed)
    choose(panel, qtbot, KEYS, "dev")
    assert panel._setup_terminal is None and panel._refresh_btn.isEnabled()
    assert "profile list changed" in panel._recovery.hint.text()


def test_manage_selects_exact_profile_and_region_without_modification(
    panel, local, qtbot, launches, monkeypatch
):
    local.write_text("[default]\nregion=us-west-1\n[profile lab-b]\nregion=ap-southeast-2\n")
    requests = []
    monkeypatch.setattr(
        mod, "fetch_overview", lambda p, r, *a, **kw: requests.append((p, r)) or SAMPLE
    )
    panel._manage_action.trigger()
    dialog = panel._profile_dialog
    dialog.profile.setCurrentText("lab-b")
    assert "ap-southeast-2" in dialog.metadata.text()
    dialog.submit.click()
    qtbot.waitUntil(lambda: bool(panel._identity))
    assert requests == [("lab-b", "ap-southeast-2")] and not launches
    assert panel_state.get_aws_context() == ("lab-b", "ap-southeast-2")


def test_success_without_requested_profile_cannot_connect_to_another(panel, local, qtbot, launches):
    choose(panel, qtbot, CONSOLE, "missing")
    local.write_text("[default]\nregion=us-west-1\n")
    launches[0][0].completed.emit("success")
    qtbot.waitUntil(lambda: panel._recovery.title.text() == "Profile unavailable")
    assert panel._identity is None and not panel._pending
    assert panel._profile_combo.count() == 1


@pytest.mark.parametrize("end", ["shutdown", "switch", "fail"])
def test_setup_lifetime_and_late_callback(panel, qtbot, local, launches, monkeypatch, end):
    choose(panel, qtbot, SSO, "lost")
    window = launches[0][0]
    requests = []
    monkeypatch.setattr(mod, "fetch_overview", lambda p, r, *a, **kw: requests.append(p) or SAMPLE)
    if end == "shutdown":
        panel.shutdown()
    elif end == "switch":
        panel._profile_combo.addItem("other")
        panel._profile_combo.setCurrentText("other")
    else:
        window.completed.emit("failed")
        assert panel._recovery.add_account.isVisible()
    local.write_text("[profile lost]\nregion=us-west-2\n")
    window.completed.emit("success")
    assert panel._setup_terminal is None and not panel._active_login
    if end == "switch":
        qtbot.waitUntil(lambda: bool(panel._identity))
        assert requests == ["other"] and panel._profile == "other"
    else:
        assert not requests and panel._identity is None


@pytest.mark.skipif(sys.platform == "win32", reason="The stand-in CLI uses a POSIX terminal")
@pytest.mark.parametrize(
    "method,end",
    [
        (CONSOLE, "success"),
        (SSO, "success"),
        (KEYS, "success"),
        (KEYS, "cancel"),
        (CONSOLE, "failure"),
        (SSO, "shutdown"),
    ],
)
def test_setup_cli_integration(qtbot, monkeypatch, local, method, end, caplog):
    """Interactive CLI in an isolated home, followed by actual STS and listing subprocesses."""
    from tests.ui.test_agent_aws_smoke import _STAND_IN

    folder = local.parent
    program = folder / "aws"
    program.write_text(_STAND_IN.format(python=sys.executable))
    program.chmod(0o755)
    if end == "failure":
        (folder / "reject").touch()
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setenv("AWS_CONFIG_FILE", "$HOME/config")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "${HOME}/credentials")
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    panel = mod.AwsPanel()
    qtbot.addWidget(panel)
    panel_state.set_terminal_reader(lambda: "original terminal")
    panel.show()
    try:
        qtbot.waitUntil(lambda: panel._recovery.title.text() == "Connect to AWS")
        assert not (folder / "calls").exists()
        choose(panel, qtbot, method, "team-dev")
        terminal = panel._setup_terminal
        assert terminal is not None and not terminal.terminal.auto_copy
        qtbot.waitUntil(
            lambda: "PRIVATE_LOGIN_PROMPT" in terminal.emulator.get_all_text(), timeout=10000
        )
        assert "PRIVATE_" not in panel_text.describe(panel)
        assert "PRIVATE_" not in panel_text.describe(terminal)
        process = terminal._pty
        if end == "shutdown":
            panel.shutdown()
        elif end == "cancel":
            panel._recovery.cancel_setup.click()
        else:
            process.write(b"PRIVATE_ANSWER\n")
        qtbot.waitUntil(lambda: panel._setup_terminal is None, timeout=10000)
        assert process._master_fd is None and not process.is_running
        if end == "success":
            qtbot.waitUntil(lambda: bool(panel._last_refresh), timeout=10000)
            assert panel._profile == "team-dev" and panel._region == "ap-southeast-2"
            assert panel._overview["lambda"][0]["name"] == "smoke-function"
            assert panel_state.get_aws_context() == ("team-dev", "ap-southeast-2")
        else:
            assert not panel._identity and not local.exists()
        calls = [json.loads(line) for line in (folder / "calls").read_text().splitlines()]
        assert calls[:2] == [["--version"], [*method.command, "--profile", "team-dev"]]
        assert [a[0] for a in calls[2:]] == (["sts", "lambda", "sts"] if end == "success" else [])
        for args in calls[2:]:
            assert args[args.index("--profile") + 1] == "team-dev"
            if args[0] == "sts":
                assert args[args.index("--region") + 1] == "ap-southeast-2"
        assert panel_state.read_terminal() == "original terminal"
        assert "PRIVATE_" not in panel_text.describe(panel) + caplog.text + str(calls)
    finally:
        panel.shutdown()
        panel_state.clear()


def test_confirmation_is_bound_to_the_original_profile(panel, local, qtbot, launches, monkeypatch):
    local.write_text("[profile original]\n[profile second]\n")

    def change_destination(*args):
        panel._profile_dialog.profile.setEditText("second")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", change_destination)
    choose(panel, qtbot, KEYS, "original")
    assert not launches and panel._profile_dialog.isVisible()


@pytest.mark.parametrize("exit_code,expected", [(0, "success"), (1, "failed"), (None, "cancelled")])
def test_setup_windows_console_lifecycle(panel, monkeypatch, local, exit_code, expected):
    from types import SimpleNamespace

    from polyglot_ai.ui.panels import aws_session

    calls = []

    class Console:
        def __init__(self, argv, cwd, env):
            calls.append((argv, cwd, env))

        def poll(self):
            return exit_code

        def terminate(self):
            calls.append("closed")

    monkeypatch.setattr(aws_session, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(aws_session, "ConsoleJob", Console)
    runtime = aws_cli.CliRuntime("aws.exe", str(local.parent), {"AWS_PAGER": ""})
    terminal = mod.AwsSetupWindow(panel, "Test")
    outcomes = []
    terminal.completed.connect(outcomes.append)
    terminal.start(runtime, setup_arguments(SSO, "team dev"), lambda: calls.append("validated"))
    terminal._check_process()
    if exit_code is None:
        assert not outcomes
        terminal.close()
    assert outcomes == [expected] and not terminal._poll.isActive()
    assert calls == [
        "validated",
        (["aws.exe", "configure", "sso", "--profile", "team dev"], runtime.cwd, runtime.env),
        "closed",
    ]


@pytest.mark.parametrize("name", ["default", "work"])
def test_first_reload_selects_real_profile_and_configured_region(
    panel, local, qtbot, monkeypatch, name
):
    local.write_text(
        ("[default]" if name == "default" else "[profile work]") + "\nregion=ap-southeast-2\n"
    )
    calls = []
    monkeypatch.setattr(mod, "fetch_overview", lambda p, r, *a, **k: calls.append((p, r)) or SAMPLE)
    panel._recovery.reload.click()
    qtbot.waitUntil(lambda: bool(panel._identity))
    assert calls == [(name, "ap-southeast-2")]
    assert (
        panel._profile_combo.count() == 1 and panel._region_combo.currentText() == "ap-southeast-2"
    )
    panel._on_region_changed("us-west-2")
    qtbot.waitUntil(lambda: bool(panel._identity))
    panel._reload_action.trigger()
    qtbot.waitUntil(lambda: len(calls) == 3)
    assert calls[-1] == (name, "us-west-2")
    local.unlink()
    panel._reload_action.trigger()
    qtbot.waitUntil(lambda: panel._recovery.title.text() == "Profile unavailable")
    assert not panel._identity and len(calls) == 3


def test_existing_tab_separator_profile_cannot_skip_confirmation(
    panel, local, qtbot, launches, monkeypatch
):
    local.write_text("[profile\tdev]\nregion=eu-west-1\n")
    asked = []
    monkeypatch.setattr(
        QMessageBox, "question", lambda *a: asked.append(a[2]) or QMessageBox.StandardButton.No
    )
    choose(panel, qtbot, KEYS, "dev")
    assert len(asked) == 1 and "dev" in asked[0] and not launches


@pytest.mark.parametrize(
    "setting,method",
    [
        ("sso_session=corp", KEYS),
        ("aws_access_key_id=PRIVATE", CONSOLE),
        ("login_session=PRIVATE", SSO),
        ("source_profile=source", KEYS),
        ("credential_process=PRIVATE", KEYS),
        ("aws_session_token=PRIVATE", KEYS),
    ],
)
def test_setup_prevents_mixing_providers(panel, local, qtbot, launches, setting, method):
    local.write_text("[profile dev]\n" + setting + "\n")
    panel._open_setup(method=method)
    dialog = panel._profile_dialog
    qtbot.waitUntil(lambda: dialog.checked)
    dialog.profile.setEditText("dev")
    assert not dialog.submit.isEnabled() and "new profile" in dialog.warning.text()
    assert "PRIVATE" not in repr(dialog.profiles) + dialog.warning.text()
    dialog.profile.setEditText("second")
    assert dialog.submit.isEnabled() and not launches


@pytest.mark.parametrize("role", [False, True])
def test_console_renewal_rechecks_selected_account_and_region(
    panel, local, qtbot, launches, monkeypatch, role
):
    source = "console" if role else "default"
    local.write_text(
        ("[default]\nsource_profile=console\n[profile console]\n" if role else "[default]\n")
        + "login_session=PRIVATE\nregion=eu-central-1\n"
    )
    panel._region = "us-west-1"
    panel._placeholder_profile = False
    panel._connection_error(
        "Error loading login session token: Please reauthenticate with 'aws login'."
    )
    assert panel._recovery.renew.isVisible() and panel._recovery.primary is panel._recovery.renew
    assert not launches and panel._recovery.add_account.isHidden()
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    calls = []
    monkeypatch.setattr(mod, "fetch_overview", lambda p, r, *a, **k: calls.append((p, r)) or SAMPLE)
    panel._recovery.renew.click()
    dialog = panel._profile_dialog
    qtbot.waitUntil(lambda: dialog.checked)
    assert not dialog.method.isEnabled() and not dialog.profile.isEnabled()
    dialog.submit.click()
    window, argv = launches[0]
    assert argv == ["login", "--profile", source] and not calls
    window.completed.emit("success")
    qtbot.waitUntil(lambda: bool(panel._identity))
    assert calls == [("default", "us-west-1")]


def test_provider_error_stays_out_of_service_rows_and_panel_reader(panel, qtbot, monkeypatch):
    import subprocess

    def execute(self, cmd, **kw):
        if cmd[1] == "sts":
            return subprocess.CompletedProcess(cmd, 0, json.dumps(SAMPLE["identity"]), "")
        return subprocess.CompletedProcess(
            cmd, 1, "", "Error when retrieving credentials from custom-process: token=PRIVATE_CODE"
        )

    monkeypatch.setattr(aws_cli.CliProcesses, "execute", execute)
    monkeypatch.setattr(aws_cli, "run", REAL_RUN)
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    panel._refresh()
    qtbot.waitUntil(lambda: panel._recovery.title.text() == "Credential provider failed")
    assert not panel._identity and not panel._context.can_dispatch()
    assert "PRIVATE_CODE" not in panel_text.describe(
        panel
    ) + panel._recovery.diagnostic.text() + repr(panel._overview)


def test_profile_paths_shared_by_discovery_and_setup(tmp_path, monkeypatch):
    folder = tmp_path / "team config"
    folder.mkdir()
    config = folder / "config"
    credentials = folder / "credentials"
    config.write_text("[profile work]\nsso_session=corp\n")
    credentials.write_text("[personal]\naws_access_key_id=PRIVATE\n")
    monkeypatch.setenv("PROFILE_DIR", str(folder))
    monkeypatch.setenv("AWS_CONFIG_FILE", "$PROFILE_DIR/config")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "${PROFILE_DIR}/credentials")
    monkeypatch.setattr(aws_cli.shutil, "which", lambda *a, **kw: "fake-aws")
    runtime = aws_cli.CliRuntime.capture()
    assert runtime.env["AWS_CONFIG_FILE"] == str(config)
    assert runtime.env["AWS_SHARED_CREDENTIALS_FILE"] == str(credentials)
    existing = aws_cli.profiles(strict=True)
    assert existing["work"].conflict(KEYS.provider)
    assert existing["personal"].conflict(SSO.provider)
    assert "PRIVATE" not in repr(existing) + repr(runtime)
    monkeypatch.setenv("PROFILE_DIR", str(tmp_path))
    assert aws_cli.profiles(strict=True, runtime=runtime) == existing


@pytest.mark.parametrize("selector", ["login_session", "role_arn"])
@pytest.mark.parametrize("stage", ["dialog", "confirmation"])
def test_renewal_rejects_changed_account_in_source_chain(
    panel, local, launches, qtbot, monkeypatch, selector, stage
):
    original = (
        "[default]\nsource_profile=source\nrole_arn=arn:aws:iam::111122223333:role/dev\n"
        "[profile source]\nlogin_session=arn:aws:iam::444455556666:user/PRIVATE\n"
    )
    account = "111122223333" if selector == "role_arn" else "444455556666"
    changed = original.replace(account, "777788889999")
    local.write_text(original)
    panel._connection_error("Error loading login session token")
    panel._recovery.renew.click()
    dialog = panel._profile_dialog
    qtbot.waitUntil(lambda: dialog.checked)
    if stage == "dialog":
        local.write_text(changed)

    def confirm(*args):
        if stage == "confirmation":
            local.write_text(changed)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    dialog.submit.click()
    assert not launches
    assert "PRIVATE" not in repr(dialog.profiles) + panel_text.describe(panel)
    assert "changed" in dialog.warning.text() + panel._recovery.hint.text()


@pytest.mark.parametrize("selector", ["sso_role_name", "sso_account_id", "sso_start_url"])
def test_sso_login_rechecks_account_before_launch(panel, local, monkeypatch, selector):
    cfg = (
        "[default]\nsso_session=work\nsso_role_name=dev\nsso_account_id=111122223333\n"
        "[sso-session work]\nsso_start_url=https://example.invalid/start\nsso_region=us-east-1\n"
    )
    local.write_text(cfg)
    jobs = []
    monkeypatch.setattr(mod, "run_in_thread", lambda work, done, *a, **k: jobs.append((work, done)))
    monkeypatch.setattr(aws_cli, "sign_in", lambda *a, **k: pytest.fail("Account changed"))
    panel._sign_in()
    work, done = jobs.pop()
    local.write_text(cfg.replace(selector + "=", selector + "=changed-"))
    done(work())
    assert not jobs and not panel._active_login
    assert panel._recovery.title.text() == "Profile unavailable"


@pytest.mark.parametrize(
    "change", ["role", "intermediate", "console", "missing", "invalid", "unchanged"]
)
def test_console_renewal_revalidates_destination_after_terminal_exit(
    panel, local, launches, qtbot, monkeypatch, change
):
    original = (
        "[default]\nsource_profile=middle\nrole_arn=arn:aws:iam::111122223333:role/Dev\n"
        "[profile middle]\nsource_profile=base\nrole_arn=arn:aws:iam::222233334444:role/Intermediate\n"
        "[profile base]\nlogin_session=arn:aws:iam::444455556666:user/PRIVATE\n"
    )
    local.write_text(original)
    panel._placeholder_profile = False
    panel._region = "eu-west-1"
    panel._connection_error("Error loading login session token")
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    panel._recovery.renew.click()
    dialog = panel._profile_dialog
    qtbot.waitUntil(lambda: dialog.checked)
    dialog.submit.click()
    window, args = launches[0]
    assert args == ["login", "--profile", "base"]
    calls = []
    monkeypatch.setattr(
        mod, "fetch_overview", lambda p, r, *a, **kw: calls.append((p, r)) or SAMPLE
    )
    local.write_text(
        {
            "role": original.replace("111122223333", "999988887777"),
            "intermediate": original.replace("role/Intermediate", "role/Other"),
            "console": original.replace("444455556666", "999988887777"),
            "missing": original.split("[profile base]")[0],
            "invalid": "[broken",
            "unchanged": original + "\noutput=json\n",
        }[change]
    )
    window.completed.emit("success")
    if change == "unchanged":
        qtbot.waitUntil(lambda: bool(panel._identity))
        assert calls == [("default", "eu-west-1")]
    else:
        qtbot.waitUntil(lambda: panel._recovery.title.text() == "AWS sign-in profile changed")
        assert not calls and not panel._identity and not panel._context.can_dispatch()
        assert panel._recovery.reload.isVisible()
        assert "PRIVATE" not in panel_text.describe(panel) + panel._recovery.diagnostic.text()
