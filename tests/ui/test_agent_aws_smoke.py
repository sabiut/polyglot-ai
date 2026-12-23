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

#: Records its arguments, then answers the two commands used here. The files
#: ``hold`` and ``fail`` beside it make it wait, or fail as the CLI does.
_STAND_IN = """#!{python}
import json, os, sys, time
from pathlib import Path

here = Path(__file__).parent
args = sys.argv[1:]
with open(here / "calls", "a") as log:
    log.write(json.dumps(args) + "\\n")
deadline = time.monotonic() + 30
while (here / "hold").exists() and time.monotonic() < deadline:
    time.sleep(0.02)
if (here / "fail").exists():
    sys.exit("An error occurred (ResourceNotFoundException): No cluster found for name: prod.")
if args[:2] == ["sts", "get-caller-identity"]:
    print(json.dumps({{"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:user/smoke"}}))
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
    qtbot.waitUntil(lambda: len(aws.calls) == 2, timeout=10_000)
    assert "added to kubeconfig" not in panel._status_label.text()
    aws.hold.unlink()
    qtbot.waitUntil(
        lambda: "prod added to kubeconfig" in panel._status_label.text(), timeout=10_000
    )
    assert kubeconfig.read_text() == "current-context: prod\n"
    for call in aws.calls:
        assert call[:4] == ["eks", "update-kubeconfig", "--name", "prod"]
        assert _option(call, "--profile") == "smoke"
        assert _option(call, "--region") == "eu-west-1"
