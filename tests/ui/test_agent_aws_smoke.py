"""End-to-end smoke tests: agent commands and AWS calls, from request to effect.

Tool calls take the steps chat takes: arguments prepared, approval decided,
then run by the real registry and sandbox. AWS calls start a real process,
but it is a stand-in ``aws`` put first on PATH: tests never run the
developer's own (see ``tests/conftest.py``). So these cover everything up to
the command line the app sends, and not how AWS itself answers it.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

pytest.importorskip("PyQt6")

from polyglot_ai.core import panel_state
from polyglot_ai.core.ai.tools import ToolRegistry, parse_arguments, prepare_arguments
from polyglot_ai.core.bridge import EventBus
from polyglot_ai.core.file_ops import FileOperations
from polyglot_ai.core.sandbox import Sandbox
from polyglot_ai.ui.panels.aws_panel import AwsPanel

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="mkdir and the stand-in aws need a POSIX system"
)

#: Records its arguments, then simulates AWS CLI setup and service calls. The files
#: ``hold`` and ``fail`` beside it make it wait, or fail as the CLI does.
_STAND_IN = """#!{python}
import json, os, sys, time
from pathlib import Path

here = Path(__file__).parent
args = sys.argv[1:]
with open(here / "calls", "a") as log:
    log.write(json.dumps(args) + "\\n")
if args==["--version"]:
    print("aws-cli/2.35.1")
    sys.exit(0)
if args[0] in ("login","configure"):
    assert sys.stdin.isatty()
    print("PRIVATE_LOGIN_PROMPT",flush=True)
    if input() != "PRIVATE_ANSWER":
        sys.exit(2)
    if (here/"reject").exists():
        sys.exit("PRIVATE_ERROR")
    Path(os.environ["AWS_CONFIG_FILE"]).write_text("[profile " + args[-1] + "]\\nregion=ap-southeast-2\\n")
    sys.exit(0)
deadline = time.monotonic() + 30
while ((here / "hold").exists() or (here / ("hold-" + args[0])).exists()) and time.monotonic() < deadline:
    time.sleep(0.02)
if (here / "expired").exists():
    if args[:2] == ["sso", "login"]:
        (here / "expired").unlink()
        print("private sign-in output")
        sys.exit(0)
    sys.exit("aws: [ERROR]: An error occurred (InvalidClientTokenId) when calling GetCallerIdentity")
if args[0] != "sts" and (here / "fail").exists():
    sys.exit("An error occurred (ResourceNotFoundException): No cluster found for name: prod.")
if args[:2] == ["sts", "get-caller-identity"]:
    print(json.dumps({{"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/smoke"}}))
elif args[:2] == ["ssm", "start-session"]:
    if "i-dead" in args:
        sys.exit("SessionManagerPlugin is not found. private diagnostic")
    if "i-abc" in args:
        import subprocess
        subprocess.Popen([sys.executable, str(here / "helper.py")])
        sys.exit(0)
    print("session ready", flush=True)
    (here / "runtime").write_text(json.dumps([os.getenv("FAKE_USER"), os.getcwd(), sys.stdin.isatty()]))
    while (here / "active").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
elif args[:2] == ["lambda", "list-functions"]:
    print(json.dumps({{"Functions": [{{"FunctionName": "smoke-function"}}]}}))
elif args[:2] == ["eks", "update-kubeconfig"]:
    name = args[args.index("--name") + 1]
    Path(os.environ["KUBECONFIG"]).write_text("current-context: " + name + "\\n")
    print("Added new context " + name)
else:
    sys.exit("unexpected command: " + " ".join(args))
"""


@pytest.fixture
def project(tmp_path):
    root = tmp_path.resolve() / "project"
    root.mkdir()
    return root


@pytest.fixture
def registry(project):
    ops = FileOperations(EventBus())
    ops.set_project_root(project)
    return ToolRegistry(Sandbox(project), ops)


class _StandInAws:
    def __init__(self, folder) -> None:
        self.hold = folder / "hold"
        self.fail = folder / "fail"
        self._calls = folder / "calls"

    @property
    def calls(self) -> list[list[str]]:
        if not self._calls.exists():
            return []
        return [json.loads(line) for line in self._calls.read_text().splitlines()]


@pytest.fixture
def aws(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    program = folder / "aws"
    program.write_text(_STAND_IN.format(python=sys.executable))
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "kubeconfig"))
    stand_in = _StandInAws(folder)
    yield stand_in
    stand_in.hold.unlink(missing_ok=True)
    panel_state.clear()


def _option(call: list[str], name: str) -> str:
    return call[call.index(name) + 1]


def test_bootstrap_command_workflow(registry, project):
    registry.enable_bootstrap_mode(duration_seconds=60)

    # A plain scaffolding command runs without asking, and does its work.
    plain = prepare_arguments("shell_exec", '{"command": "mkdir made"}')
    assert not registry.needs_approval("shell_exec", parse_arguments(plain))
    asyncio.run(registry.execute("shell_exec", plain))
    assert (project / "made").is_dir()

    # With a second command attached it asks, and even then never runs.
    chained = prepare_arguments("shell_exec", '{"command": "mkdir first && mkdir second"}')
    assert registry.needs_approval("shell_exec", parse_arguments(chained))
    result = asyncio.run(registry.execute("shell_exec", chained))
    assert "not allowed" in result
    assert [p.name for p in project.iterdir() if p.is_dir()] == ["made"]


def test_aws_tool_workflow(registry, aws):
    panel_state.set_aws_context("smoke", "eu-west-1")

    # One call runs with the profile and region chosen in the panel.
    single = prepare_arguments("aws_cli", '{"command": "sts get-caller-identity"}')
    assert not registry.needs_approval("aws_cli", parse_arguments(single))
    result = asyncio.run(registry.execute("aws_cli", single))
    assert "user/smoke" in result
    assert len(aws.calls) == 1
    assert _option(aws.calls[0], "--profile") == "smoke"
    assert _option(aws.calls[0], "--region") == "eu-west-1"

    # Two run together are refused before approval, and start nothing.
    double = '{"command": "sts get-caller-identity"}' * 2
    with pytest.raises(ValueError, match="separate call"):
        prepare_arguments("aws_cli", double)
    assert "separate call" in asyncio.run(registry.execute("aws_cli", double))
    assert len(aws.calls) == 1


def test_kubeconfig_workflow(qtbot, aws, tmp_path, monkeypatch):
    kubeconfig = tmp_path / "kubeconfig"
    panel = AwsPanel()
    qtbot.addWidget(panel)
    monkeypatch.setattr(panel, "_confirm", lambda title, text: True)  # the user says yes
    panel._profile, panel._region = "smoke", "eu-west-1"

    panel._set_identity({"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/smoke"})
    # The command fails: the error is shown, and nothing claims it was added.
    aws.fail.touch()
    panel._eks_update_kubeconfig("prod")
    qtbot.waitUntil(lambda: "No cluster found" in panel._details.toPlainText(), timeout=10_000)
    assert "added to kubeconfig" not in panel._status_label.text()
    assert not kubeconfig.exists()

    # It succeeds: said only once the command has finished, not while it runs.
    aws.fail.unlink()
    aws.hold.touch()
    panel._eks_update_kubeconfig("prod")
    qtbot.waitUntil(lambda: len(aws.calls) == 3, timeout=10_000)
    assert "added to kubeconfig" not in panel._status_label.text()
    aws.hold.unlink()
    qtbot.waitUntil(
        lambda: "prod added to kubeconfig" in panel._status_label.text(), timeout=10_000
    )
    assert kubeconfig.read_text() == "current-context: prod\n"
    assert [call[0] for call in aws.calls] == ["sts", "eks", "sts", "eks"]
    for call in aws.calls[1::2]:
        assert call[:4] == ["eks", "update-kubeconfig", "--name", "prod"]
        assert _option(call, "--profile") == "smoke"
        assert _option(call, "--region") == "eu-west-1"


@pytest.mark.parametrize("test_only", [False, True])
@pytest.mark.parametrize("recovers", [False, True])
def test_stalled_identity_stops_cli_and_retries_original_operation(
    qtbot, aws, tmp_path, monkeypatch, test_only, recovers
):
    """Hold the CLI open until the panel cancels it. Never release a stale success."""
    from polyglot_ai.ui.panels import aws_panel as mod

    config = tmp_path / "config"
    config.write_text("[profile lab-b]\nregion = ap-southeast-2\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    panel = AwsPanel()
    qtbot.addWidget(panel)
    aws.hold.touch()
    panel.show()
    qtbot.waitUntil(lambda: len(aws.calls) == 1, timeout=10000)
    wait = panel._wait
    assert wait.cancel.isVisible()
    if test_only:
        panel._test_action.trigger()
        qtbot.waitUntil(lambda: len(aws.calls) == 2, timeout=10000)
    group = panel._work.overview
    assert group._active and wait.timer.isActive()
    before = len(aws.calls)
    # Only shorten the deadline after the subprocess has actually started.
    monkeypatch.setattr(wait, "LIMIT_MS", wait.clock.elapsed() + 150)
    qtbot.waitUntil(lambda: wait.attempt.retrying, timeout=3000)
    monkeypatch.setattr(wait, "LIMIT_MS", 15000)
    assert wait.cancel.isVisible() and "Automatic retry" in wait.label.text()
    qtbot.waitUntil(lambda: not group._active, timeout=3000)
    assert group.stopped.is_set()
    qtbot.waitUntil(lambda: len(aws.calls) == before + 1, timeout=10000)
    assert all(call[:2] == ["sts", "get-caller-identity"] for call in aws.calls)
    if not recovers:
        retry = panel._work.overview
        monkeypatch.setattr(wait, "LIMIT_MS", wait.clock.elapsed() + 150)
        qtbot.waitUntil(
            lambda: panel._recovery.title.text() == "Connection timed out", timeout=3000
        )
        qtbot.waitUntil(lambda: not retry._active, timeout=3000)
        assert retry.stopped.is_set() and wait.isHidden()
        assert panel._identity is None and not panel._pending
        assert not panel._checking_identity and not panel._context.can_dispatch()
        assert len(aws.calls) == before + 1 and "automatic retry" in panel._recovery.hint.text()
        monkeypatch.setattr(wait, "LIMIT_MS", 15000)
        before = len(aws.calls)
    aws.hold.unlink()
    if not recovers:
        panel._recovery.primary.click()
    if test_only:
        qtbot.waitUntil(
            lambda: panel._recovery.title.text() == "Connection verified", timeout=10000
        )
        assert [call[0] for call in aws.calls[before:]] == ["sts"]
    else:
        qtbot.waitUntil(lambda: bool(panel._last_refresh), timeout=10000)
        assert [call[0] for call in aws.calls[before:]] == ["sts", "lambda", "sts"]
    assert wait.isHidden() and not wait.timer.isActive()
    for call in aws.calls:
        assert _option(call, "--profile") == "lab-b"
        assert _option(call, "--region") == "ap-southeast-2"


def test_reconnect_sso_workflow(qtbot, aws, tmp_path, monkeypatch):
    """A real CLI subprocess rejects STS, logs in, verifies again and loads a resource."""
    from polyglot_ai.ui.panels import aws_panel

    config = tmp_path / "config"
    config.write_text("[profile smoke]\nsso_session = corp\nregion = eu-west-1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.setattr(aws_panel, "RESOURCE_TYPES", [aws_panel.BY_KEY["lambda"]])
    (tmp_path / "bin" / "expired").touch()
    panel = AwsPanel()
    qtbot.addWidget(panel)
    panel.show()
    qtbot.waitUntil(lambda: panel._recovery.login.isVisible(), timeout=10000)
    assert len(aws.calls) == 1
    assert "InvalidClientTokenId" in panel._recovery.diagnostic.text()
    panel._recovery.login.click()
    qtbot.waitUntil(lambda: bool(panel._last_refresh), timeout=15000)
    assert [call[:2] for call in aws.calls] == [
        ["sts", "get-caller-identity"],
        ["sso", "login"],
        ["sts", "get-caller-identity"],
        ["lambda", "list-functions"],
        ["sts", "get-caller-identity"],
    ]
    for call in aws.calls:
        assert _option(call, "--profile") == "smoke"
    assert aws.calls[1] == ["sso", "login", "--profile", "smoke"]
    assert panel._overview["lambda"][0]["name"] == "smoke-function"
    assert panel._recovery.isHidden()
    assert not panel._recovery.diagnostic.text()


def test_ssm_terminal_handoff_checks_actual_cli_caller(qtbot, aws, tmp_path, monkeypatch):
    panel = AwsPanel()
    qtbot.addWidget(panel)
    panel._loaded_once = True
    panel._profile, panel._region = "smoke", "eu-west-1"
    panel.run_in_terminal = lambda *_: pytest.fail("SSM must never write to the existing shell")
    panel._set_identity({"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/smoke"})
    runtime = tmp_path / "bin" / "runtime"
    (tmp_path / "bin" / "active").touch()
    with monkeypatch.context() as env:
        env.setenv("FAKE_USER", "verified")
        env.chdir(tmp_path / "bin")
        aws.hold.touch()
        panel._connect_ssm("i-01234")
        panel._connect_ssm("i-01234")
        qtbot.waitUntil(lambda: bool(aws.calls), timeout=10000)
        env.setenv("FAKE_USER", "different")
        env.chdir(tmp_path)
        env.setenv("PATH", str(tmp_path))
        aws.hold.unlink()
        qtbot.waitUntil(lambda: runtime.exists() and runtime.stat().st_size > 0, timeout=10000)
        assert json.loads(runtime.read_text()) == [
            "verified",
            str((tmp_path / "bin").resolve()),
            True,
        ]
        session = panel._ssm.active["i-01234"]
        qtbot.waitUntil(lambda: "session ready" in session.emulator.get_all_text())
        panel._connect_ssm("i-01234")
        assert not panel._ssm.pending
        assert aws.calls[1] == [
            "ssm",
            "start-session",
            "--target",
            "i-01234",
            "--profile",
            "smoke",
            "--region",
            "eu-west-1",
        ]
    panel._set_identity({"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/other"})
    assert not panel._ssm.active and not session._pty.is_running
    panel._connect_ssm("i-56789")
    qtbot.waitUntil(lambda: panel._recovery.title.text() == "AWS identity changed", timeout=10000)
    assert [call[0] for call in aws.calls] == ["sts", "ssm", "sts"]


def test_ssm_exit_releases_target_and_keeps_terminal_reader_private(qtbot, aws):
    from polyglot_ai.ui.panel_text import describe

    panel = AwsPanel()
    qtbot.addWidget(panel)
    panel._loaded_once = True
    panel._profile, panel._region = "smoke", "eu-west-1"
    panel._set_identity({"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/smoke"})
    panel_state.set_terminal_reader(lambda: "original terminal")
    from polyglot_ai.ui.panels.aws_session import AwsSessionWindow

    for n in (1, 2):
        panel._connect_ssm("i-1234")
        qtbot.waitUntil(lambda: not panel._ssm.pending and not panel._ssm.active, timeout=10000)
        assert "Session Manager ended" in panel._session_status.text()
        assert len(aws.calls) == 2 * n
        windows = panel.findChildren(AwsSessionWindow)
        assert len(windows) == n
        assert "session ready" in windows[-1].emulator.get_all_text()
        assert windows[-1]._pty._master_fd is None
        assert panel_state.read_terminal() == "original terminal"
        assert "session ready" not in describe(panel)
    panel._connection_error("ExpiredToken")
    assert all(not win.isVisible() for win in windows)


def test_ssm_plugin_failure_private_and_retryable(qtbot, aws):
    panel = AwsPanel()
    qtbot.addWidget(panel)
    panel._loaded_once = True
    panel._profile, panel._region = "smoke", "eu-west-1"
    panel._set_identity({"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/smoke"})
    for attempt in (1, 2):
        panel._connect_ssm("i-dead")
        qtbot.waitUntil(lambda: not panel._ssm.pending and not panel._ssm.active, timeout=10000)
        assert len(aws.calls) == 2 * attempt
        text = panel._session_status.text()
        assert "failed" in text and "install Session Manager plugin" in text
        assert "private diagnostic" not in text


@pytest.mark.parametrize("event", ["close", "caller", "expiry"])
def test_ssm_stops_plugin_after_cli_exits(qtbot, aws, tmp_path, event):
    # The plugin owns the PTY after the CLI exits, and ignores SIGTERM.
    folder = tmp_path / "bin"
    (folder / "helper.py").write_text("""
import os, signal, time
from pathlib import Path
folder = Path(__file__).parent
signal.signal(signal.SIGTERM, signal.SIG_IGN)
(folder / 'ready').touch()
for _ in range(500):
    if (folder / 'closed').exists():
        (folder / 'survived').touch()
        break
    time.sleep(.01)
""")
    panel = AwsPanel()
    qtbot.addWidget(panel)
    panel._loaded_once = True
    panel._profile, panel._region = "smoke", "eu-west-1"
    panel._set_identity({"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/smoke"})
    panel._connect_ssm("i-abc")
    qtbot.waitUntil(lambda: (folder / "ready").exists(), timeout=10000)
    session = panel._ssm.active["i-abc"]
    qtbot.waitUntil(lambda: "running" in panel._session_status.text(), timeout=5000)
    if event == "close":
        session.close()
        assert "ended" in panel._session_status.text()
    elif event == "expiry":
        panel._connection_error("ExpiredToken")
    else:
        panel._set_identity({"Account": "555566667777", "Arn": "arn:aws:iam::555566667777:root"})
    assert not panel._ssm.active and session._pty._master_fd is None
    assert session._pty.exit_code == 0
    (folder / "closed").touch()
    qtbot.wait(150)
    assert not (folder / "survived").exists()
    if event != "close":
        assert "i-abc" not in panel._session_status.text()


def test_destroying_panel_during_active_session_releases_reader(aws, tmp_path, qtbot, caplog):
    from PyQt6.QtCore import QCoreApplication, QEvent

    (tmp_path / "bin" / "active").touch()
    panel = AwsPanel()
    panel._loaded_once = True
    panel._profile, panel._region = "smoke", "eu-west-1"
    panel._set_identity({"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/smoke"})
    panel._connect_ssm("i-0123")
    try:
        qtbot.waitUntil(lambda: (tmp_path / "bin" / "runtime").exists(), timeout=10000)
        process = panel._ssm.active["i-0123"]._pty
    finally:
        panel.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not process.is_running and process._master_fd is None
    assert process.exit_code is not None
    assert "callback failed" not in caplog.text


def test_quit_with_pending_ssm_and_confirmed_action(aws, tmp_path):
    """Run Qt's real quit signal and subsequent event processing in a separate app."""
    import subprocess

    script = """
from pathlib import Path
import sys, time
from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QSettings, QTimer
from polyglot_ai.ui.panels import aws_panel as mod

root = Path(sys.argv[1])
app = QApplication([])
panel = mod.AwsPanel()
panel._loaded_once = True
panel._preferences = QSettings(str(root/'prefs.ini'), QSettings.Format.IniFormat)
panel._profile, panel._region = "smoke", "eu-west-1"
panel._set_identity({"Account":"111122223333","Arn":"arn:aws:iam::111122223333:user/smoke"})
panel._ask = lambda *_: True
threads = []
start = mod.run_in_thread
def record(*args,**kw):
    threads.append(start(*args,**kw))
mod.run_in_thread = record
panel.show()
panel._connect_ssm("i-123")
panel._eks_update_kubeconfig("staging")
deadline = time.monotonic()+10
while time.monotonic() < deadline:
    calls = root/'bin'/'calls'
    if calls.exists() and calls.read_text().count("get-caller-identity") == 2:
        break
    time.sleep(.01)
else:
    raise AssertionError("Preflight checks did not start")
QTimer.singleShot(0,app.quit)
app.exec()
(root/'bin'/'hold').unlink()
for worker in threads:
    worker.join(10)
    assert not worker.is_alive()
# App cleanup can run the Qt event loop again after aboutToQuit.
QTimer.singleShot(100,app.quit)
app.exec()
assert not panel._context.authenticated
assert not panel._ssm.active and not panel._ssm.pending
assert len(threads)==2
"""
    aws.hold.touch()
    subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        check=True,
        timeout=40,
        env=dict(
            os.environ,
            QT_QPA_PLATFORM="offscreen",
            AWS_CONFIG_FILE=str(tmp_path / "config"),
            AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / "credentials"),
        ),
    )
    assert [call[:2] for call in aws.calls] == [["sts", "get-caller-identity"]] * 2
    assert not (tmp_path / "kubeconfig").exists()


@pytest.mark.parametrize("operation", ["discovery", "login"])
def test_shutdown_reaps_active_panel_cli_without_releasing_it(
    aws, tmp_path, monkeypatch, qtbot, operation
):
    from polyglot_ai.ui.panels import aws_panel as mod
    from polyglot_ai.core import aws_cli

    config = tmp_path / "config"
    config.write_text("[profile smoke]\nsso_session = corp\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setattr(mod, "RESOURCE_TYPES", [mod.BY_KEY["lambda"]])
    panel = AwsPanel()
    qtbot.addWidget(panel)
    panel._loaded_once = True
    panel._profile, panel._region = "smoke", "eu-west-1"
    service = "lambda" if operation == "discovery" else "sso"
    hold = tmp_path / "bin" / ("hold-" + service)
    hold.touch()
    original = aws_cli.subprocess.Popen
    children = []

    def start(argv, **kw):
        proc = original(argv, **kw)
        if argv[1:2] == [service]:
            children.append(proc)
        return proc

    monkeypatch.setattr(aws_cli.subprocess, "Popen", start)
    try:
        if operation == "discovery":
            panel._refresh()
        else:
            panel._sign_in()
        qtbot.waitUntil(
            lambda: bool(children) and any(call[0] == service for call in aws.calls), timeout=10000
        )
        assert children[0].poll() is None
        panel.shutdown()
        qtbot.waitUntil(lambda: children[0].returncode is not None, timeout=3000)
        assert children[0].returncode < 0
        assert not panel._context.authenticated
        assert [call[0] for call in aws.calls] == (
            ["sts", "lambda"] if operation == "discovery" else ["sso"]
        )
    finally:
        hold.unlink()
