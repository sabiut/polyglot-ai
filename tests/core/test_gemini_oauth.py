"""Gemini on a Google account, through the Antigravity CLI (``core/ai/gemini_oauth.py``).

The CLI here is a stand-in that prints the events Antigravity's
documentation describes. Three things matter most and each has its own
section: no tool may run, no key may be billed, and the sign-in is the
CLI's to keep.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from polyglot_ai.constants import EVT_AI_ERROR
from polyglot_ai.core.ai import gemini_oauth as agy
from polyglot_ai.core.ai import model_catalog
from polyglot_ai.core.ai.gemini_oauth import GeminiOAuthClient
from polyglot_ai.core.bridge import EventBus

_MODELS = (
    "gemini-4-neon-xhigh       Gemini 4 Neon (XHigh)\n"
    "gemini-4-hydrogen-medium  Gemini 4 Hydrogen (Medium)\n"
    "gemini-3.6-flash-high     Gemini 3.6 Flash (High)\n"
)


class _Cli:
    """What ``agy login --status`` and ``agy models`` answer, and what was run."""

    def __init__(self) -> None:
        self.signed_in = True
        self.who = ""  # what the status line says after "Signed in as"
        self.models = _MODELS
        self.models_exit = 0
        self.runs: list[tuple[list[str], dict]] = []

    def run(self, args, **kw):
        self.runs.append((list(args), kw))
        if args[1:] == ["login", "--status"]:
            said = f"Signed in as {self.who} (Google OAuth).\n" if self.who else ""
            if not self.signed_in:
                return subprocess.CompletedProcess(
                    args, 1, b"", b"Error: not signed in; run 'agy login' to sign in"
                )
            return subprocess.CompletedProcess(args, 0, said.encode(), b"")
        if args[1:] == ["models"]:
            return subprocess.CompletedProcess(args, self.models_exit, self.models.encode(), b"")
        if args[1:] == ["login"]:
            self.signed_in = True
            return subprocess.CompletedProcess(args, 0, b"", b"")
        raise AssertionError(f"unexpected command: {args}")

    def ran(self, *words: str) -> int:
        return sum(1 for args, _kw in self.runs if args[1:] == list(words))


@pytest.fixture
def cli(monkeypatch, tmp_path):
    """Antigravity is installed and signed in with a Google account."""
    state = _Cli()
    monkeypatch.setattr(agy, "_DISABLED", tmp_path / "disabled")
    monkeypatch.setattr(agy.shutil, "which", lambda name: "/bin/agy" if name == "agy" else None)
    monkeypatch.setattr(subprocess, "run", state.run)
    return state


_START_AHEAD = GeminiOAuthClient.warm_up

# The installer is a shell script, run in a process group of its own and
# found by its executable bit: none of which Windows has.
_NEEDS_POSIX = pytest.mark.skipif(
    sys.platform == "win32", reason="the Antigravity installer is a POSIX shell script"
)


@pytest.fixture(autouse=True)
def one_cli_per_reply(monkeypatch):
    """No CLI is started ahead of the next prompt, except where a test asks (``ahead``)."""
    monkeypatch.setattr(GeminiOAuthClient, "warm_up", lambda *args, **kwargs: None)


class _Stdin:
    def __init__(self) -> None:
        self.data = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _Process:
    """Stands in for a headless run: prints ``events`` one line each, then exits."""

    def __init__(self, events, *, returncode=0, stderr=b"", hang=False):
        self.stdin = _Stdin()
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        for event in events:
            self.stdout.feed_data(json.dumps(event).encode() + b"\n")
        if not hang:
            self.stdout.feed_eof()
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()
        self._exit = returncode
        self.returncode = None
        self.killed = False

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = self._exit
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.feed_eof()


def _init(mode="strict") -> dict:
    return {"event": "init", "init": {"cwd": "/tmp/x", "tools": [], "permission_mode": mode}}


def _text(delta: str, state="ACTIVE") -> dict:
    return {
        "event": "step_update",
        "step_update": {"step_type": "agent_response", "state": state, "text_delta": delta},
    }


def _tool(name: str, *, state="DONE", error=None, output="") -> dict:
    info = {"name": name, "parameters": {}, "output": output}
    if error:
        info["error"] = {"type": "permission_denied", "message": error}
    return {
        "event": "step_update",
        "step_update": {"step_type": "tool", "state": state, "tool_name": name, "tool_info": info},
    }


def _result(response="", *, status="SUCCESS", error="", usage=None) -> dict:
    body = {"conversation_id": "c1", "status": status, "response": response, "num_turns": 1}
    if error:
        body["error"] = error
    if usage:
        body["usage"] = usage
    return {"event": "result", "result": body}


def _starts_the_cli() -> None:
    """Skip where the provider will not start the CLI at all.

    It runs the CLI in a Linux sandbox, and elsewhere refuses before
    starting anything (see ``test_off_linux_...``). A test that stands
    in for the CLI has nothing to stand in for there.
    """
    if not agy.sys.platform.startswith("linux"):
        pytest.skip("the Google sign-in runs its CLI only in its Linux sandbox")


def _spawn(monkeypatch, process):
    _starts_the_cli()
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(agy.asyncio, "create_subprocess_exec", spawn)
    return spawn


async def _chat(client, model="gemini-4-neon-xhigh", **kw):
    messages = kw.pop("messages", [{"role": "user", "content": "private text"}])
    return [c async for c in client.stream_chat(messages, model=model, **kw)]


def _said(chunks) -> str:
    return "".join(c.delta_content or "" for c in chunks)


# ── Sign-in ──────────────────────────────────────────────────────────


def test_signed_in_follows_the_cli(cli):
    assert GeminiOAuthClient(EventBus()).is_authenticated

    cli.signed_in = False

    assert not GeminiOAuthClient(EventBus()).is_authenticated


def test_without_the_cli_nobody_is_signed_in(cli, monkeypatch):
    monkeypatch.setattr(agy.shutil, "which", lambda name: None)

    client = GeminiOAuthClient(EventBus())

    assert not client.is_authenticated and not client.is_cli_available()
    assert cli.runs == []


@_NEEDS_POSIX
def test_the_cli_is_found_where_its_installer_puts_it(cli, monkeypatch, tmp_path):
    """A desktop launcher's PATH often has no ``~/.local/bin``."""
    monkeypatch.setattr(agy.shutil, "which", lambda name: None)
    assert not GeminiOAuthClient.is_cli_available()

    home_bin = tmp_path / "bin"
    home_bin.mkdir()
    (home_bin / "agy").write_text("#!/bin/sh\n")
    monkeypatch.setattr(agy, "_INSTALL_DIR", home_bin)
    assert not GeminiOAuthClient.is_cli_available()  # there, but not runnable

    (home_bin / "agy").chmod(0o755)
    assert GeminiOAuthClient.is_cli_available()
    assert GeminiOAuthClient(EventBus()).is_authenticated
    assert cli.runs[-1][0] == [str(home_bin / "agy"), "login", "--status"]


_SCRIPT = b"#!/bin/bash\necho installing\n"


def _installer(
    monkeypatch, tmp_path, *, download=_SCRIPT, curl_exit=0, exit_code=0, leaves_cli=True
):
    """No CLI yet; ``curl`` and ``bash`` exist; download and installer behave as told.

    Returns the commands run, each with what the installer file held at
    that moment.
    """
    home_bin = tmp_path / "bin"
    monkeypatch.setattr(agy, "_INSTALL_DIR", home_bin)
    monkeypatch.setattr(
        agy.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("curl", "bash") else None
    )
    runs = []

    def run(args, env, timeout):
        if args[0] == "curl":
            target = Path(args[args.index("--output") + 1])
            if download is not None:
                target.write_bytes(download)
            runs.append((list(args), env, download))
            return curl_exit, "curl: (18) transfer closed" if curl_exit else ""
        runs.append((list(args), env, Path(args[1]).read_bytes()))
        if leaves_cli:
            home_bin.mkdir(exist_ok=True)
            (home_bin / "agy").write_text("#!/bin/sh\n")
            (home_bin / "agy").chmod(0o755)
        return exit_code, "E: disk full" if exit_code else "done"

    monkeypatch.setattr(agy, "_run_command", run)
    return runs


def _ran(runs) -> list[str]:
    return [args[0] for args, _env, _content in runs]


def test_the_installer_is_downloaded_whole_then_run(monkeypatch, tmp_path):
    """Not piped into a shell: a download cut short would run as far as it got."""
    monkeypatch.setenv("GEMINI_API_KEY", "not-for-the-installer")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    runs = _installer(monkeypatch, tmp_path)

    assert agy.install_cli() == (True, "Antigravity CLI installed")

    (curl, env, _), (bash, _, ran_script) = runs
    assert curl[0] == "curl" and curl[-1] == "https://antigravity.google/cli/install.sh"
    assert curl[curl.index("--proto") + 1] == "=https"  # never over plain http
    assert curl[curl.index("--proto-redir") + 1] == "=https"  # nor after a redirect
    assert "--fail" in curl
    assert bash[0] == "bash" and ran_script == _SCRIPT
    assert "GEMINI_API_KEY" not in env
    assert env["HTTPS_PROXY"] == "http://proxy.example:3128"  # or it can't download
    assert not Path(bash[1]).exists()  # the downloaded copy is not left behind


def test_an_interrupted_download_is_never_run(monkeypatch, tmp_path):
    runs = _installer(monkeypatch, tmp_path, download=b"#!/bin/bash\nrm -rf ", curl_exit=18)

    installed, message = agy.install_cli()

    assert not installed
    assert message == "The installer could not be downloaded: curl: (18) transfer closed"
    assert _ran(runs) == ["curl"]


@pytest.mark.parametrize(
    "download, why",
    [
        (b"", "the download was empty"),
        (None, "nothing was downloaded"),
        (b"<html><body>Sign in to the hotel wifi</body></html>", "not an install script"),
        (b"\x7fELF\x00\x01", "not an install script"),
        (b"#!/bin/bash\n" + b"x" * 1_100_000, "too large"),
    ],
    # Named, not left to pytest: it would name each case after its
    # download, and the last is over a megabyte. That name goes in an
    # environment variable (too long for Windows, so the test errored
    # there) and on one line of the report (which never finished
    # printing, and held the run open until it was cut off).
    ids=["empty", "nothing", "a web page", "a program", "too large"],
)
def test_a_download_that_is_not_an_install_script_is_never_run(
    monkeypatch, tmp_path, download, why
):
    runs = _installer(monkeypatch, tmp_path, download=download)

    installed, message = agy.install_cli()

    assert not installed and message.startswith("The installer was not run:") and why in message
    assert _ran(runs) == ["curl"]


def test_a_cli_that_is_already_there_is_not_installed_again(cli):
    assert agy.install_cli() == (True, "Antigravity CLI is installed")
    assert cli.runs == []


def test_a_failed_install_passes_on_the_installers_last_words(monkeypatch, tmp_path):
    _installer(monkeypatch, tmp_path, exit_code=1, leaves_cli=False)

    assert agy.install_cli() == (False, "The installer failed: E: disk full")


def test_an_install_that_leaves_no_cli_is_not_called_a_success(monkeypatch, tmp_path):
    _installer(monkeypatch, tmp_path, leaves_cli=False)

    installed, message = agy.install_cli()

    assert not installed and "agy is not in" in message


def test_without_curl_nothing_is_run(monkeypatch, tmp_path):
    runs = _installer(monkeypatch, tmp_path)
    monkeypatch.setattr(agy.shutil, "which", lambda name: "/bin/bash" if name == "bash" else None)

    assert agy.install_cli() == (False, "curl is needed to install it")
    assert runs == []


@pytest.mark.parametrize(
    "stalls, message",
    [
        ("curl", "The installer took too long to download"),
        ("bash", "The installer took too long and was stopped"),
    ],
)
def test_a_step_that_hangs_is_given_up_on(monkeypatch, tmp_path, stalls, message):
    runs = _installer(monkeypatch, tmp_path)
    behave = agy._run_command

    def run(args, env, timeout):
        if args[0] == stalls:
            runs.append((list(args), env, b""))
            return None, ""
        return behave(args, env, timeout)

    monkeypatch.setattr(agy, "_run_command", run)

    assert agy.install_cli() == (False, message)
    assert _ran(runs)[-1] == stalls


@_NEEDS_POSIX
def test_running_out_of_time_stops_what_the_command_started_too(tmp_path):
    """Killing the shell alone would leave the download it started running."""
    import os
    import time

    pid_file = tmp_path / "child.pid"
    script = f"sleep 60 & echo $! > {pid_file}; wait"

    code, _ = agy._run_command(["bash", "-c", script], dict(os.environ), timeout=1)

    assert code is None
    child = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(child, 9)
        raise AssertionError("the installer's child process was left running")


@_NEEDS_POSIX
def test_a_commands_last_words_are_passed_on():
    import os

    assert agy._run_command(
        ["bash", "-c", "echo one; echo two >&2; exit 3"], dict(os.environ), 5
    ) == (
        3,
        "two",
    )


def test_building_the_client_for_the_ui_runs_nothing(cli):
    GeminiOAuthClient(EventBus(), check=False)

    assert cli.runs == []


def test_disconnect_is_local_and_persistent(cli):
    """Antigravity stays signed in for the terminal; only this app lets go."""
    client = GeminiOAuthClient(EventBus(), check=False)

    assert client.logout() == "Disconnected from Polyglot AI"

    assert cli.runs == []  # neither ``agy logout`` nor a status check
    assert not GeminiOAuthClient(EventBus()).is_authenticated
    assert cli.ran("login", "--status") == 0  # the marker answers first


def test_signing_in_again_reconnects(cli):
    GeminiOAuthClient(EventBus(), check=False).logout()

    assert GeminiOAuthClient.run_login() is True

    assert GeminiOAuthClient(EventBus()).is_authenticated
    assert cli.ran("login") == 0  # already signed in to agy: no browser round trip


def test_sign_in_opens_the_cli_login_when_needed(cli):
    cli.signed_in = False

    assert GeminiOAuthClient.run_login() is True
    assert cli.ran("login") == 1


async def test_the_connection_check_says_when_the_cli_is_missing(cli, monkeypatch):
    monkeypatch.setattr(agy.shutil, "which", lambda name: None)

    ok, message = await GeminiOAuthClient(EventBus(), check=False).test_connection()

    assert not ok and "not installed" in message


# ── Nothing may be billed that the user didn't choose ────────────────


def test_an_api_key_in_the_environment_is_hidden_from_the_cli(cli, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "paid-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "paid-key-2")
    monkeypatch.setenv("AGY_ADC_AUTH", "true")

    GeminiOAuthClient(EventBus())

    env = cli.runs[0][1]["env"]
    assert not {"GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_ADC_AUTH"} & set(env)
    assert env["PATH"]  # the rest of the environment is passed on


async def test_a_chat_run_cannot_use_a_key_or_buy_credit(cli, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "paid-key")
    spawn = _spawn(monkeypatch, _Process([_init(), _text("Hi"), _result("Hi")]))

    await _chat(GeminiOAuthClient(EventBus()))

    args, kwargs = spawn.await_args
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["modelProvider"] == ""  # the Google account, not a configured key
    assert settings["useG1Credits"] is False  # no paid overage
    assert "GEMINI_API_KEY" not in kwargs["env"]


# ── No tool may run ──────────────────────────────────────────────────


async def test_every_kind_of_tool_action_is_denied_for_the_run(cli, monkeypatch):
    spawn = _spawn(monkeypatch, _Process([_init(), _text("Hi"), _result("Hi")]))

    await _chat(GeminiOAuthClient(EventBus()))

    args, kwargs = spawn.await_args
    settings = json.loads(args[args.index("--settings") + 1])
    assert set(settings["permissions"]["deny"]) >= {
        "command(*)",
        "read_file(*)",
        "write_file(*)",
        "read_url(*)",
        "execute_url(*)",
        "download_url(*)",
        "mcp(*)",
    }
    assert settings["permissions"]["allow"] == []
    assert settings["toolPermission"] == "strict"
    assert settings["agentMode"] == ""  # not "auto", which approves on its own
    assert "--disable-slash-commands" in args
    assert "--dangerously-skip-permissions" not in args
    # An empty directory of its own, never the project.
    assert "polyglot" not in kwargs["cwd"]


async def test_a_denied_tool_attempt_does_not_stop_the_reply(cli, monkeypatch):
    events = [
        _init(),
        _tool("run_command", error="denied by permission rule command(*)"),
        _text("I can't run commands here, but here is how."),
        _result("I can't run commands here, but here is how."),
    ]
    _spawn(monkeypatch, _Process(events))

    chunks = await _chat(GeminiOAuthClient(EventBus()))

    assert _said(chunks) == "I can't run commands here, but here is how."


async def test_a_denied_tool_as_the_real_cli_reports_it(cli, monkeypatch):
    """agy 1.5 ends a refused tool step in state ERROR, with the deny rule named."""
    denied = _tool("run_command", state="ERROR", error="Matches user-configured deny rule.")
    events = [_init(), _tool("run_command", state="ACTIVE"), denied, _text("Blocked."), _result()]
    _spawn(monkeypatch, _Process(events))

    chunks = await _chat(GeminiOAuthClient(EventBus()))

    assert _said(chunks) == "Blocked."


async def test_a_run_that_gives_up_before_starting_says_why(cli, monkeypatch):
    """Not "could not verify permissions": the CLI said what was wrong."""
    events = [_result(status="ERROR", error="authentication failed or timed out")]
    stderr = b"Error: authentication required. Run 'agy' to log in, then retry.\n"
    _spawn(monkeypatch, _Process(events, returncode=1, stderr=stderr))

    text = _said(await _chat(GeminiOAuthClient(EventBus())))

    assert "permissions" not in text
    assert "sign in" in text.lower()


async def test_a_tool_that_actually_ran_stops_everything(cli, monkeypatch):
    """The last line of defence: if a tool reports success, the run is killed."""
    process = _Process(
        [_init(), _text("Let me look. "), _tool("read_file", output="secret"), _text("It says…")],
        hang=True,
    )
    _spawn(monkeypatch, process)
    errors: list[str] = []
    bus = EventBus()
    bus.subscribe(EVT_AI_ERROR, lambda error: errors.append(error))

    chunks = await _chat(GeminiOAuthClient(bus))

    text = _said(chunks)
    assert "Antigravity ran read_file even though its tools are switched off" in text
    assert "It says" not in text  # nothing after the tool is shown
    assert process.killed
    assert len(errors) == 1


async def test_the_message_does_not_pretend_the_tool_was_prevented(cli, monkeypatch):
    _spawn(monkeypatch, _Process([_init(), _tool("write_file", output="ok")], hang=True))

    text = _said(await _chat(GeminiOAuthClient(EventBus())))

    assert "whatever that tool did has been done" in text


async def test_a_tool_still_in_progress_is_judged_when_it_finishes(cli, monkeypatch):
    events = [
        _init(),
        _tool("run_command", state="ACTIVE"),
        _tool("run_command", error="denied"),
        _text("Done."),
        _result("Done."),
    ]
    _spawn(monkeypatch, _Process(events))

    assert _said(await _chat(GeminiOAuthClient(EventBus()))) == "Done."


async def test_a_cli_set_to_approve_everything_is_refused_before_any_reply(cli, monkeypatch):
    process = _Process([_init("always-proceed"), _text("Hi")], hang=True)
    _spawn(monkeypatch, process)

    text = _said(await _chat(GeminiOAuthClient(EventBus())))

    assert "approve every tool action" in text and "Hi" not in text
    assert process.stdin.data == b""
    assert "withheld" in text
    assert process.killed


# ── Chat ─────────────────────────────────────────────────────────────


async def test_a_reply_streams_piece_by_piece(cli, monkeypatch):
    usage = {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}
    events = [
        _init(),
        _text("Hel"),
        _text("lo"),
        _text("!", state="DONE"),
        _result("Hello!", usage=usage),
    ]
    _spawn(monkeypatch, _Process(events))

    chunks = await _chat(GeminiOAuthClient(EventBus()))

    assert [c.delta_content for c in chunks[:-1]] == ["Hel", "lo", "!"]
    assert chunks[-1].finish_reason == "stop"
    assert chunks[-1].usage == {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}


async def test_the_conversation_goes_in_on_stdin_not_the_command_line(cli, monkeypatch):
    process = _Process([_init(), _text("ok"), _result("ok")])
    spawn = _spawn(monkeypatch, process)

    await _chat(
        GeminiOAuthClient(EventBus()),
        messages=[{"role": "user", "content": "the secret plan"}],
        system_prompt="You are helpful.",
    )

    args, _kwargs = spawn.await_args
    assert not any("secret plan" in str(arg) for arg in args)
    sent = json.loads(process.stdin.data)
    assert sent["event"] == "user"
    assert "the secret plan" in sent["message"]["content"]
    assert "You are helpful." in sent["message"]["content"]
    assert process.stdin.closed  # which is what ends the run
    assert args[args.index("--model") + 1] == "gemini-4-neon-xhigh"
    assert args[args.index("--input-format") + 1] == "stream-json"
    assert args[args.index("--output-format") + 1] == "stream-json"


async def test_a_cli_that_only_gives_the_finished_answer_still_works(cli, monkeypatch):
    _spawn(monkeypatch, _Process([_init(), _result("All at once")]))

    chunks = await _chat(GeminiOAuthClient(EventBus()))

    assert [c.delta_content for c in chunks[:-1]] == ["All at once"]


async def test_the_account_default_model_is_run_without_naming_one(cli, monkeypatch):
    spawn = _spawn(monkeypatch, _Process([_init(), _text("ok"), _result("ok")]))

    await _chat(GeminiOAuthClient(EventBus()), model=agy.ACCOUNT_DEFAULT)

    assert "--model" not in spawn.await_args.args


async def test_images_are_refused_with_where_to_send_them(cli, monkeypatch):
    spawn = _spawn(monkeypatch, _Process([]))
    message = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:"}}]}

    text = _said(await _chat(GeminiOAuthClient(EventBus()), messages=[message]))

    assert "Google API key" in text
    spawn.assert_not_called()


async def test_not_signed_in_never_starts_a_run(cli, monkeypatch):
    cli.signed_in = False
    spawn = _spawn(monkeypatch, _Process([]))

    text = _said(await _chat(GeminiOAuthClient(EventBus())))

    assert "isn't signed in" in text
    spawn.assert_not_called()


async def test_the_sign_in_is_checked_again_for_every_request(cli, monkeypatch):
    client = GeminiOAuthClient(EventBus())
    cli.signed_in = False  # signed out in the terminal since
    spawn = _spawn(monkeypatch, _Process([]))

    text = _said(await _chat(client))

    assert "isn't signed in" in text
    spawn.assert_not_called()


# ── Failures ─────────────────────────────────────────────────────────


async def test_the_clis_own_error_is_shown(cli, monkeypatch):
    error = (
        "invalid model selection (--model gemini-9): model gemini-9 is not recognized as a "
        "known model or custom model in settings\nAvailable models:\n  Gemini 4 Neon (XHigh)"
    )
    _spawn(monkeypatch, _Process([_init(), _result(status="ERROR", error=error)], returncode=1))
    client = GeminiOAuthClient(EventBus())

    text = _said(await _chat(client, model="gemini-9"))

    assert "`gemini-9` isn't available on this Gemini (Google account) account." in text
    assert client.hidden_models() == ["gemini-9"]


async def test_a_used_up_allowance_reads_as_a_usage_limit(cli, monkeypatch):
    error = "You have used your weekly quota for Gemini 4 Neon. It resets on Monday."
    _spawn(monkeypatch, _Process([_init(), _result(status="ERROR", error=error)], returncode=1))

    text = _said(await _chat(GeminiOAuthClient(EventBus())))

    assert "**Gemini (Google account) usage limit reached.**" in text
    assert "resets on Monday" in text


async def test_a_run_that_was_never_authenticated_says_sign_in(cli, monkeypatch):
    _spawn(monkeypatch, _Process([], returncode=1, stderr=b"Error: authentication required"))

    text = _said(await _chat(GeminiOAuthClient(EventBus())))

    assert "**Gemini (Google account) isn't signed in.**" in text


async def test_a_locked_keyring_is_explained(cli, monkeypatch):
    stderr = b"Error: failed to retrieve token: secret keyring is locked"
    _spawn(monkeypatch, _Process([], returncode=1, stderr=stderr))

    text = _said(await _chat(GeminiOAuthClient(EventBus())))

    assert "keyring is locked" in text and "Unlock it" in text


async def test_a_run_that_ends_with_nothing_is_an_error_not_an_empty_reply(cli, monkeypatch):
    _spawn(monkeypatch, _Process([_init()], returncode=0))

    text = _said(await _chat(GeminiOAuthClient(EventBus())))

    assert "ended without answering" in text


async def test_a_finished_run_with_no_text_is_an_error(cli, monkeypatch):
    _spawn(monkeypatch, _Process([_init(), _result("")]))

    text = _said(await _chat(GeminiOAuthClient(EventBus())))

    assert "without writing a reply" in text


async def test_an_error_after_part_of_the_reply_keeps_that_part(cli, monkeypatch):
    events = [_init(), _text("Half an"), _result(status="ERROR", error="server error")]
    _spawn(monkeypatch, _Process(events, returncode=1))

    text = _said(await _chat(GeminiOAuthClient(EventBus())))

    assert text.startswith("Half an") and "server error" in text


@pytest.mark.parametrize("recovers", [True, False])
async def test_a_silent_cli_is_killed_and_asked_again_once(cli, monkeypatch, recovers):
    from polyglot_ai.core.ai import stream_guard

    _starts_the_cli()
    monkeypatch.setattr(stream_guard, "THINKING_LIMIT", 0.2)
    first = _Process([_init()], hang=True)
    second = (
        _Process([_init(), _text("Ready"), _result("Ready")])
        if recovers
        else _Process([_init()], hang=True)
    )
    spawn = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr(agy.asyncio, "create_subprocess_exec", spawn)
    # The guard alone decides: no read limit of the CLI's own, except for
    # its start (30 s) and its exit.
    waits = []
    original = asyncio.wait_for

    async def record_wait(awaitable, timeout):
        waits.append(timeout)
        return await original(awaitable, timeout)

    monkeypatch.setattr(agy.asyncio, "wait_for", record_wait)
    chunks = await _chat(GeminiOAuthClient(EventBus()))

    assert spawn.call_count == 2 and first.killed
    assert None in waits and 30 in waits
    exit_waits = [wait for wait in waits if wait not in (None, 30)]
    assert bool(exit_waits) == recovers
    assert all(0 < wait <= agy._EXIT_TIMEOUT for wait in exit_waits)
    if recovers:
        assert _said(chunks) == "Ready" and chunks[-1].finish_reason == "stop"
    else:
        assert "took too long" in _said(chunks) and second.killed


# ── Models ───────────────────────────────────────────────────────────


async def test_the_accounts_models_are_listed_with_their_names(cli):
    client = GeminiOAuthClient(EventBus())

    models = await client.list_models()

    assert models == ["gemini-4-neon-xhigh", "gemini-4-hydrogen-medium", "gemini-3.6-flash-high"]
    assert client.models_verified
    assert client.is_featured("gemini-4-neon-xhigh") is True
    assert model_catalog.display_name("gemini_oauth:gemini-4-neon-xhigh") == "Gemini 4 Neon (XHigh)"
    # Through this route a model takes no images, whatever it can do
    # elsewhere; the app's tools it does get.
    assert model_catalog.capabilities("gemini_oauth:gemini-4-neon-xhigh")["vision"] is False
    assert model_catalog.supports_tools("gemini_oauth:gemini-4-neon-xhigh") is True


async def test_listing_a_model_here_takes_nothing_from_it_under_an_api_key(cli):
    """What this route can't do is its own limit, never recorded against the model."""
    await GeminiOAuthClient(EventBus()).list_models()

    assert model_catalog.supports_tools("google:gemini-4-neon-xhigh") is True
    assert model_catalog.supports_tools("gemini-4-neon-xhigh", "google") is True
    assert model_catalog.capabilities("gemini-4-neon-xhigh", "gemini_oauth")["vision"] is False


async def test_the_list_as_the_real_cli_prints_it(cli):
    """agy 1.5 separates slug and name with a tab, and chats on stderr."""
    cli.models = (
        "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
        "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
    )

    client = GeminiOAuthClient(EventBus())

    assert await client.list_models() == ["gemini-4-hydrogen-high", "gemini-4-hydrogen-low"]
    assert client.models_verified
    assert model_catalog.display_name("gemini-4-hydrogen-low") == "Gemini 4 Hydrogen (Low)"
    # The chat check spends allowance: it asks the lightest one.
    assert (await client._probe_models())[0] == "gemini-4-hydrogen-low"


async def test_two_accounts_on_one_plan_keep_separate_records(cli):
    """The status line names the account. Only a fingerprint of it is kept."""
    from polyglot_ai.core.ai import model_availability

    cli.who = "first.person@example.com"
    client = GeminiOAuthClient(EventBus())
    await client.list_models()
    first = client.account_key
    store = model_availability.store()
    store.mark_unavailable("gemini_oauth", "gemini-4-neon-xhigh", account=first)

    cli.who = "someone.else@example.com"  # changed in a terminal, same plan
    await client.refresh()
    # At once, not when the list is next fetched: a chat sent in between
    # would file its refusal under the account that just left.
    second = client.account_key
    assert second and second != first
    store.mark_unavailable("gemini_oauth", "gemini-4-hydrogen-medium", account=second)
    assert store.hidden("gemini_oauth", account=first) == ["gemini-4-neon-xhigh"]
    models = await client.list_models()

    assert client.account_key == second
    assert "gemini-4-hydrogen-medium" not in client.visible_models(models)
    assert "gemini-4-neon-xhigh" in client.visible_models(models)
    assert cli.ran("models") == 2  # the new account's list was asked for
    assert "example.com" not in first and "person" not in first

    cli.who = "first.person@example.com"
    await client.refresh()
    await client.list_models()
    assert client.account_key == first  # and its record is still there
    assert store.hidden("gemini_oauth", account=first) == ["gemini-4-neon-xhigh"]


async def test_the_list_is_cached(cli):
    client = GeminiOAuthClient(EventBus())

    await client.list_models()
    await client.list_models()

    assert cli.ran("models") == 1


async def test_lines_that_are_not_models_are_skipped(cli):
    cli.models = "Available models:\n\n" + _MODELS + "\nRun agy --model <name> to pick one.\n"

    models = await GeminiOAuthClient(EventBus()).list_models()

    assert models == ["gemini-4-neon-xhigh", "gemini-4-hydrogen-medium", "gemini-3.6-flash-high"]


async def test_when_the_cli_cannot_list_models_the_account_default_is_offered(cli):
    """The sign-in stays usable: one entry that runs whatever the account defaults to."""
    cli.models, cli.models_exit = "", 1
    client = GeminiOAuthClient(EventBus())

    models = await client.list_models()

    assert models == [agy.ACCOUNT_DEFAULT]
    assert not client.models_verified
    assert model_catalog.display_name(agy.ACCOUNT_DEFAULT) == "Gemini (account default)"


async def test_signed_out_lists_nothing(cli):
    cli.signed_in = False

    assert await GeminiOAuthClient(EventBus()).list_models() == []
    assert cli.ran("models") == 0


async def test_another_plans_list_does_not_inherit_refused_models(cli):
    from polyglot_ai.core.ai import model_availability

    client = GeminiOAuthClient(EventBus())
    await client.list_models()
    model_availability.store().mark_unavailable(
        "gemini_oauth", "gemini-4-neon-xhigh", account=client.account_key
    )
    assert "gemini-4-neon-xhigh" not in client.visible_models(await client.list_models())

    # A different plan offers a different set.
    cli.models = _MODELS + "gemini-4-argon-max        Gemini 4 Argon (Max)\n"
    models = await client.refresh_models()

    assert "gemini-4-neon-xhigh" in client.visible_models(models)


def _refuse(model="gemini-4-neon-xhigh", account=""):
    from polyglot_ai.core.ai import model_availability

    model_availability.store().mark_unavailable("gemini_oauth", model, account=account)
    return model_availability.store()


async def test_signing_in_starts_with_no_models_held_against_the_account(cli):
    """Two accounts on one plan are offered the same list, so look the same."""
    client = GeminiOAuthClient(EventBus())
    await client.list_models()
    store = _refuse(account=client.account_key)

    assert GeminiOAuthClient.run_login() is True

    assert store.hidden("gemini_oauth", account=client.account_key) == []


async def test_disconnecting_forgets_what_the_account_was_refused(cli):
    client = GeminiOAuthClient(EventBus())
    await client.list_models()
    store = _refuse(account=client.account_key)
    key = client.account_key

    client.logout()

    assert store.hidden("gemini_oauth", account=key) == []


async def test_being_found_signed_out_forgets_it_too(cli):
    """Signed out in a terminal: whoever signs in next may be someone else."""
    client = GeminiOAuthClient(EventBus())
    await client.list_models()
    store = _refuse(account=client.account_key)
    key = client.account_key

    cli.signed_in = False
    await client.refresh()

    assert store.hidden("gemini_oauth", account=key) == []


async def test_a_sign_in_that_lasts_keeps_its_record(cli):
    client = GeminiOAuthClient(EventBus())
    await client.list_models()
    store = _refuse(account=client.account_key)

    await client.refresh()
    again = GeminiOAuthClient(EventBus())  # the app was restarted
    await again.list_models()

    assert store.hidden("gemini_oauth", account=again.account_key) == ["gemini-4-neon-xhigh"]


async def test_a_reply_that_starts_and_then_fails_is_not_a_working_chat(cli, monkeypatch):
    """The check used to stop at the first words and call it working."""
    events = [_init(), _text("O"), _result(status="ERROR", error="internal error")]
    _spawn(monkeypatch, _Process(events, returncode=1))

    health = await GeminiOAuthClient(EventBus()).check_health()

    assert (health.signed_in, health.chat_ok) == (True, False)
    assert not health.ok and health.headline != "Chat working"


async def test_a_reply_cut_off_before_its_result_is_not_a_working_chat(cli, monkeypatch):
    _spawn(monkeypatch, _Process([_init(), _text("O")], returncode=1, stderr=b"killed"))

    health = await GeminiOAuthClient(EventBus()).check_health()

    assert not health.chat_ok


async def test_the_chat_check_starts_with_the_lightest_model(cli, monkeypatch):
    spawn = _spawn(monkeypatch, _Process([_init(), _text("OK"), _result("OK")]))

    health = await GeminiOAuthClient(EventBus()).check_health()

    assert health.ok and health.model == "gemini-3.6-flash-high"
    assert spawn.await_count == 1


async def test_signed_in_but_out_of_allowance_is_told_apart(cli, monkeypatch):
    error = "You have used your weekly quota. It resets on Monday."
    _spawn(monkeypatch, _Process([_init(), _result(status="ERROR", error=error)], returncode=1))

    health = await GeminiOAuthClient(EventBus()).check_health()

    assert (health.signed_in, health.chat_ok) == (True, False)
    assert health.badge == "Limit reached"


async def test_bad_init_never_receives_project_data(cli, monkeypatch):
    for bad in [_init("unknown"), _text("unverified")]:
        proc = _Process([bad, _result("ok")])
        _spawn(monkeypatch, proc)
        assert "withheld" in _said(await _chat(GeminiOAuthClient(EventBus())))
        assert not proc.stdin.data


async def test_failed_exit_after_result_is_not_a_healthy_chat(cli, monkeypatch):
    _spawn(monkeypatch, _Process([_init("request-review"), _result("ok")], returncode=1))
    assert not (await GeminiOAuthClient(EventBus()).check_health()).ok


def test_private_environment_variables_are_absent(cli, monkeypatch):
    monkeypatch.setenv("SOME_PRIVATE_TOKEN", "sensitive")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "service-account.json")
    assert "SOME_PRIVATE_TOKEN" not in agy._env()
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in agy._env()


def test_isolated_process_has_no_access_to_host_project(tmp_path):
    from pathlib import Path
    import subprocess
    import sys
    import pytest

    if not sys.platform.startswith("linux") or not Path("/usr/bin/bwrap").exists():
        pytest.skip("Linux Bubblewrap integration")
    marker = tmp_path / "workspace.py"
    marker.write_text("private")
    launcher = Path(agy.__file__).with_name("agy_sandbox.py")
    result = subprocess.run(
        [sys.executable, "-I", "-S", launcher, "/usr/bin/ls", "/bin", "/work", str(marker)],
        cwd=tmp_path,
        capture_output=True,
        timeout=10,
    )
    if b"bwrap:" in result.stderr and (
        b"permitted" in result.stderr or b"namespace" in result.stderr
    ):
        pytest.skip("user namespaces disabled")
    assert result.returncode != 0
    assert b"agy" in result.stdout
    assert b"workspace.py" in result.stderr and b"No such file" in result.stderr
    assert b"bash" not in result.stdout


def _mounts(args) -> dict[str, tuple[str, str]]:
    """``{path inside the sandbox: (how, path outside)}`` for everything under the home."""
    found = {}
    for i, arg in enumerate(args):
        if arg in ("--bind", "--ro-bind", "--dev-bind") and args[i + 2].startswith("/home/"):
            found[args[i + 2]] = (arg, args[i + 1])
    return found


@pytest.fixture
def agy_home(tmp_path, monkeypatch):
    """A home folder as Antigravity leaves it once someone has signed in."""
    from polyglot_ai.core.ai import agy_sandbox

    home = tmp_path / "home"
    (home / ".gemini" / "antigravity-cli" / "conversations").mkdir(parents=True)
    (home / ".gemini" / "antigravity-unified-session").write_text("")
    (home / ".ssh").mkdir()
    monkeypatch.setattr(agy_sandbox.Path, "home", classmethod(lambda cls: home))
    return home


def test_the_isolated_cli_sees_one_read_only_marker_from_the_real_home(agy_home):
    """Without it the CLI is signed out: every run ended in "Access denied"."""
    from polyglot_ai.core.ai import agy_sandbox

    args = agy_sandbox.command("/usr/bin/true")

    marker = agy_home / ".gemini" / "antigravity-unified-session"
    assert _mounts(args) == {
        "/home/chat/.gemini/antigravity-unified-session": ("--ro-bind", str(marker))
    }
    # Nothing from the real home is writable, the CLI's history included.
    assert "--bind" not in args
    assert not any("antigravity-cli" in a or ".ssh" in a for a in args)


def test_other_things_named_like_antigravity_stay_out(agy_home):
    """The folder was matched by pattern once: anything called antigravity* got in."""
    from polyglot_ai.core.ai import agy_sandbox

    (agy_home / ".gemini" / "antigravity-backup").mkdir()
    (agy_home / ".gemini" / "antigravity-notes.txt").write_text("private")
    (agy_home / ".gemini" / "config").mkdir()

    args = agy_sandbox.command("/usr/bin/true")

    assert list(_mounts(args)) == ["/home/chat/.gemini/antigravity-unified-session"]


def test_a_marker_that_is_a_link_is_not_followed(agy_home, tmp_path):
    from polyglot_ai.core.ai import agy_sandbox

    secret = tmp_path / "id_rsa"
    secret.write_text("PRIVATE KEY")
    marker = agy_home / ".gemini" / "antigravity-unified-session"
    marker.unlink()
    marker.symlink_to(secret)

    args = agy_sandbox.command("/usr/bin/true")

    assert _mounts(args) == {}
    assert str(secret) not in args


def test_a_state_folder_that_is_a_link_is_not_followed(agy_home, tmp_path):
    from polyglot_ai.core.ai import agy_sandbox

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "antigravity-unified-session").write_text("")
    real = agy_home / ".gemini"
    real.rename(tmp_path / "moved")
    real.symlink_to(elsewhere)

    assert _mounts(agy_sandbox.command("/usr/bin/true")) == {}


def test_a_marker_that_is_a_folder_is_not_mounted(agy_home):
    from polyglot_ai.core.ai import agy_sandbox

    marker = agy_home / ".gemini" / "antigravity-unified-session"
    marker.unlink()
    marker.mkdir()

    assert _mounts(agy_sandbox.command("/usr/bin/true")) == {}


def test_before_any_sign_in_there_is_nothing_to_mount(tmp_path, monkeypatch):
    from polyglot_ai.core.ai import agy_sandbox

    monkeypatch.setattr(agy_sandbox.Path, "home", classmethod(lambda cls: tmp_path))

    assert _mounts(agy_sandbox.command("/usr/bin/true")) == {}


async def test_two_clients_do_not_share_who_is_signed_in(cli):
    """The account is the client's own, not something left lying in the module."""
    cli.who = "first.person@example.com"
    first = GeminiOAuthClient(EventBus())
    await first.list_models()

    cli.who = "someone.else@example.com"
    second = GeminiOAuthClient(EventBus())
    await second.list_models()

    assert first.account_key != second.account_key
    cli.who = "first.person@example.com"
    again = GeminiOAuthClient(EventBus())
    await again.list_models()
    assert again.account_key == first.account_key


async def test_a_named_accounts_record_outlives_a_disconnect(cli):
    """It is that account's, and the same account finds it again."""
    from polyglot_ai.core.ai import model_availability

    cli.who = "first.person@example.com"
    client = GeminiOAuthClient(EventBus())
    await client.list_models()
    key = client.account_key
    model_availability.store().mark_unavailable("gemini_oauth", "gemini-4-neon-xhigh", account=key)

    client.logout()
    assert GeminiOAuthClient.run_login() is True
    back = GeminiOAuthClient(EventBus())
    await back.list_models()

    assert back.account_key == key
    assert "gemini-4-neon-xhigh" not in back.visible_models(await back.list_models())


def test_download_disables_curl_config_before_other_options(monkeypatch, tmp_path):
    runs = _installer(monkeypatch, tmp_path)
    assert agy.install_cli()[0]
    assert runs[0][0][:2] == ["curl", "--disable"]


async def test_superseded_model_list_cannot_change_the_new_account(cli, monkeypatch):
    import threading

    cli.who = "first@example.com"
    client = GeminiOAuthClient(EventBus())
    started = threading.Event()
    release = threading.Event()

    def fetch():
        started.set()
        assert release.wait(5)
        return [("old-only", "Old account model")]

    monkeypatch.setattr(agy, "_list_models", fetch)
    old = asyncio.create_task(client.list_models())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        cli.who = "second@example.com"
        await client.refresh()
        key = client.account_key
        monkeypatch.setattr(agy, "_list_models", lambda: [("new-only", "Current model")])
        assert await client.list_models() == ["new-only"]
    finally:
        release.set()
    assert await old == ["new-only"]
    assert client.is_featured("new-only") is True
    assert client.is_featured("old-only") is None
    assert model_catalog.display_name("old-only") != "Old account model"
    assert client.account_key == key


async def test_logout_discards_pending_status_check(cli, monkeypatch):
    import threading

    client = GeminiOAuthClient(EventBus())
    started = threading.Event()
    release = threading.Event()

    def check_status():
        started.set()
        assert release.wait(5)
        return True, "previous-account"

    monkeypatch.setattr(agy, "_sign_in", check_status)
    pending = asyncio.create_task(client.refresh())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        client.logout()
    finally:
        release.set()
    assert not await pending
    assert client.account_key == ""
    assert await client.list_models() == []


# ── Plan, Agent and web search: the app's tools ─────────────────────

_APP_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "file_read",
            "description": "Read a file from the project.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {"type": "function", "function": {"name": "git_status", "description": "Show git status."}},
]
_REFUSED = 'permission check failed for mcp "app/x": Matches user-configured deny rule.'


def _asks(tool: str, arguments=None, *, state="ERROR", server="app") -> dict:
    """A request for one of the app's tools, as agy 1.5 reports it: refused."""
    info = {
        "name": "call_mcp_tool",
        "parameters": {"Arguments": arguments or {}, "ServerName": server, "ToolName": tool},
    }
    if state == "ERROR":
        info["error"] = {"type": "TOOL_ERROR", "message": _REFUSED}
    return {
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "state": state,
            "tool_name": "call_mcp_tool",
            "tool_info": info,
        },
    }


def _turn_done(**usage) -> dict:
    """The model finished a turn; its tool requests, if any, follow."""
    return {
        "event": "step_update",
        "step_update": {"step_type": "agent_response", "state": "DONE", "usage": usage},
    }


async def _post(url: str, token: str, method: str) -> tuple[int, dict]:
    """One JSON-RPC request to the tool listing, as the CLI would send it."""
    import urllib.error
    import urllib.request

    def send():
        request = urllib.request.Request(
            url,
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method}).encode(),
            headers={"Authorization": token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as answer:
                return answer.status, json.loads(answer.read() or b"{}")
        except urllib.error.HTTPError as refused:
            return refused.code, {}

    return await asyncio.to_thread(send)


def _spawn_with_tools(monkeypatch, process):
    """Like ``_spawn``, and asks the tool listing what it lists while the run is on."""
    _starts_the_cli()
    seen: dict = {}

    async def spawn(*args, cwd=None, env=None, **kw):
        seen.update(args=args, env=env, cwd=cwd)
        listing = (env or {}).get("POLYGLOT_AI_TOOL_SERVERS")
        if listing:
            seen["servers"] = json.loads(Path(listing).read_text())
            server = seen["servers"]["mcpServers"]["app"]
            seen["url"] = server["serverUrl"]
            token = server["headers"]["Authorization"]
            seen["listed"] = await _post(seen["url"], token, "tools/list")
            seen["without_token"] = await _post(seen["url"], "Bearer guess", "tools/list")
        return process

    monkeypatch.setattr(agy.asyncio, "create_subprocess_exec", spawn)
    return seen


def _calls(chunks) -> list[tuple[str, str]]:
    from polyglot_ai.core.ai.tool_streaming import ToolCallAccumulator

    together = ToolCallAccumulator()
    for chunk in chunks:
        together.add_chunk(chunk.tool_calls)
    built = together.build()
    assert len({call.id for call in built}) == len(built)  # each told apart
    return [(call.function_name, call.arguments) for call in built]


async def test_an_app_tool_the_model_asks_for_goes_to_the_chat_and_the_cli_is_stopped(
    cli, monkeypatch
):
    # The real CLI would now tell the model it was refused and carry on.
    process = _Process(
        [
            _init(),
            _turn_done(input_tokens=16000, output_tokens=110),
            _asks("file_read", {"path": "README.md"}, state="ACTIVE"),
            _asks("file_read", {"path": "README.md"}),
        ],
        hang=True,
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _calls(chunks) == [("file_read", '{"path": "README.md"}')]
    last = chunks[-1]
    assert last.finish_reason == "tool_calls"
    assert last.usage == {"prompt_tokens": 16000, "completion_tokens": 110, "total_tokens": 16110}
    assert process.killed


async def test_the_cli_is_told_of_the_apps_tools_and_still_denies_every_action(cli, monkeypatch):
    process = _Process([_init(), _text("Done."), _result("Done.")])
    seen = _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(
        GeminiOAuthClient(EventBus()), tools=_APP_TOOLS, system_prompt="private project notes"
    )

    assert _said(chunks) == "Done." and chunks[-1].finish_reason == "stop"

    # Nothing about what the CLI may do has changed: the app's tools are
    # refused by it like any other, and that refusal is what is read.
    args = seen["args"]
    settings = json.loads(args[args.index("--settings") + 1])
    assert set(settings["permissions"]["deny"]) == set(agy._DENY_EVERYTHING)
    assert "mcp(*)" in settings["permissions"]["deny"]
    assert settings["permissions"]["allow"] == [] and settings["toolPermission"] == "strict"
    assert "--dangerously-skip-permissions" not in args

    # Listed on this computer only, to whoever holds the run's token.
    assert seen["url"].startswith("http://127.0.0.1:")
    status, answer = seen["listed"]
    assert status == 200
    assert [tool["name"] for tool in answer["result"]["tools"]] == ["file_read", "git_status"]
    assert seen["without_token"][0] == 401
    # The token is in a file the sandbox is shown, not on the command line.
    token = seen["servers"]["mcpServers"]["app"]["headers"]["Authorization"]
    assert token.removeprefix("Bearer ") not in str(args)

    # The model is given the definitions, the CLI's own copy being out of its reach.
    prompt = json.loads(process.stdin.data)["message"]["content"]
    assert '"name": "file_read"' in prompt and '"required": ["path"]' in prompt
    assert "call_mcp_tool" in prompt and "private project notes" in prompt
    assert "private" not in str(args) and "file_read" not in str(args)


async def test_the_listing_is_gone_when_the_run_is(cli, monkeypatch):
    seen = _spawn_with_tools(monkeypatch, _Process([_init(), _text("Hi"), _result("Hi")]))

    await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    host, port = seen["url"].removeprefix("http://").split("/")[0].split(":")
    with pytest.raises(OSError):
        await asyncio.open_connection(host, int(port))
    assert not Path(seen["env"]["POLYGLOT_AI_TOOL_SERVERS"]).exists()


async def test_several_tools_asked_for_together_all_reach_the_chat(cli, monkeypatch):
    process = _Process(
        [
            _init(),
            _text("Looking."),
            _turn_done(input_tokens=5, output_tokens=7),
            _asks("git_status", state="ACTIVE"),
            _asks("git_status"),
            _asks("file_read", {"path": "a.py"}, state="ACTIVE"),
            _asks("file_read", {"path": "a.py"}),
        ],
        hang=True,
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _said(chunks) == "Looking."
    assert _calls(chunks) == [("git_status", "{}"), ("file_read", '{"path": "a.py"}')]
    assert process.killed


async def test_what_the_model_says_after_being_refused_is_not_shown(cli, monkeypatch):
    """The CLI tells the model its request was refused; the chat is about to run it."""
    process = _Process(
        [
            _init(),
            _asks("git_status"),
            _text("I was not allowed to do that."),
            _result("I was not allowed to do that."),
        ]
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _calls(chunks) == [("git_status", "{}")]
    assert _said(chunks) == ""
    assert chunks[-1].finish_reason == "tool_calls"


async def test_a_refused_tool_of_the_clis_own_is_not_passed_to_the_chat(cli, monkeypatch):
    events = [
        _init(),
        _tool("read_file", state="ERROR", error="Matches user-configured deny rule."),
        _asks("file_read", {"path": "x"}, server="someone-elses"),
        _asks("not_one_of_ours"),
        _text("I can't do that here."),
        _result("I can't do that here."),
    ]
    _spawn_with_tools(monkeypatch, _Process(events))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _calls(chunks) == []
    assert _said(chunks) == "I can't do that here."
    assert chunks[-1].finish_reason == "stop"


async def test_an_app_tool_the_cli_ran_itself_stops_everything(cli, monkeypatch):
    """Only the chat runs the app's tools. The CLI letting one through is a fault."""
    ran = _asks("file_read", {"path": "README.md"}, state="DONE")
    _spawn_with_tools(monkeypatch, _Process([_init(), ran, _text("It says"), _result("It says")]))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _calls(chunks) == []
    assert "Antigravity ran call_mcp_tool" in chunks[-1].delta_content


async def test_earlier_tool_calls_and_results_are_part_of_the_conversation(cli, monkeypatch):
    process = _Process([_init(), _text("It says Demo."), _result("It says Demo.")])
    _spawn_with_tools(monkeypatch, process)
    messages = [
        {"role": "user", "content": "first line of the readme?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "file_read", "arguments": '{"path": "README.md"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "# Demo"},
    ]

    await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS, messages=messages)

    prompt = json.loads(process.stdin.data)["message"]["content"]
    turns = json.loads(prompt.split("\nConversation: ", 1)[1])
    assert turns == [
        {"role": "user", "content": "first line of the readme?"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_1", "name": "file_read", "arguments": {"path": "README.md"}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "# Demo"},
    ]


async def test_without_tools_nothing_is_listed_and_the_model_is_told_it_has_none(cli, monkeypatch):
    process = _Process([_init(), _text("Hi"), _result("Hi")])
    seen = _spawn_with_tools(monkeypatch, process)

    await _chat(GeminiOAuthClient(EventBus()))

    assert "POLYGLOT_AI_TOOL_SERVERS" not in seen["env"]
    prompt = json.loads(process.stdin.data)["message"]["content"]
    assert "You cannot run tools" in prompt and "call_mcp_tool" not in prompt


# ── The sandbox is shown where the app's tools are listed ───────────


def test_the_tool_listing_is_the_clis_only_mcp_configuration(agy_home, tmp_path):
    from polyglot_ai.core.ai import agy_sandbox

    listing = tmp_path / "tool-servers.json"
    listing.write_text("{}")
    # The user's own servers, configured for Antigravity itself.
    (agy_home / ".gemini" / "config").mkdir()
    (agy_home / ".gemini" / "config" / "mcp_config.json").write_text('{"mcpServers": {}}')

    mounts = _mounts(agy_sandbox.command("/usr/bin/true", tool_servers=str(listing)))

    assert mounts["/home/chat/.gemini/config/mcp_config.json"] == ("--ro-bind", str(listing))
    assert not any(
        str(agy_home / ".gemini" / "config") in source for _how, source in mounts.values()
    )


def test_a_tool_listing_that_is_a_link_or_missing_is_not_mounted(agy_home, tmp_path):
    from polyglot_ai.core.ai import agy_sandbox

    secret = tmp_path / "secret.json"
    secret.write_text("{}")
    link = tmp_path / "tool-servers.json"
    link.symlink_to(secret)

    for listing in (str(link), str(tmp_path / "missing.json"), "", None):
        mounts = _mounts(agy_sandbox.command("/usr/bin/true", tool_servers=listing))
        assert "/home/chat/.gemini/config/mcp_config.json" not in mounts


async def test_a_run_that_faults_after_the_model_asked_passes_no_tool_on(cli, monkeypatch):
    """Asked for one of the app's tools, then the CLI ran one of its own."""
    from polyglot_ai.core.ai.models import FINISH_ERROR

    events = [
        _init(),
        _asks("file_read", {"path": "README.md"}),
        _tool("run_command", state="DONE", output="deleted"),
    ]
    process = _Process(events, hang=True)
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert not any(chunk.tool_calls for chunk in chunks)
    assert chunks[-1].finish_reason == FINISH_ERROR
    assert "Antigravity ran run_command" in chunks[-1].delta_content


async def test_tool_requests_reach_the_chat_together_once_the_run_is_over(cli, monkeypatch):
    process = _Process(
        [_init(), _asks("git_status"), _asks("file_read", {"path": "a.py"})], hang=True
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    carrying = [chunk.tool_calls for chunk in chunks if chunk.tool_calls]
    assert len(carrying) == 1
    assert [call["function"]["name"] for call in carrying[0]] == ["git_status", "file_read"]
    assert [call["index"] for call in carrying[0]] == [0, 1]


def test_the_account_default_model_can_use_the_apps_tools(cli):
    """The stand-in offered when the CLI lists no models was left marked text-only."""
    GeminiOAuthClient(EventBus(), check=False)

    model = f"gemini_oauth:{agy.ACCOUNT_DEFAULT}"
    assert model_catalog.supports_tools(model) is True
    assert model_catalog.capabilities(model)["tools"] is True
    assert model_catalog.capabilities(model)["vision"] is False


# ── A run that ends badly gives up what the model asked for ──────────


def _step(kind, state="DONE", **fields):
    return {"event": "step_update", "step_update": {"step_type": kind, "state": state, **fields}}


@pytest.mark.parametrize("step", ["error_message", "progress", "retry"])
async def test_intermediate_update_does_not_release_tools_before_failure(cli, monkeypatch, step):
    from polyglot_ai.core.ai.models import FINISH_ERROR

    events = [
        _init(),
        _asks("git_status"),
        _step(step),
        _result(status="ERROR", error="server error"),
    ]
    _spawn_with_tools(monkeypatch, _Process(events, returncode=1))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert not _calls(chunks)
    assert chunks[-1].finish_reason == FINISH_ERROR
    assert "server error" in _said(chunks)


@pytest.mark.parametrize(
    "tail", [[], [_text("Recovered")], [_result("Done.")]], ids=["silent", "next-turn", "success"]
)
async def test_pending_tools_are_discarded_after_error_update(cli, monkeypatch, tail):
    from polyglot_ai.core.ai.models import FINISH_ERROR

    monkeypatch.setattr(agy, "_MORE_CALLS_WITHIN", 0.1)
    process = _Process([_init(), _asks("git_status"), _step("error_message"), *tail], hang=not tail)
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert not _calls(chunks)
    assert chunks[-1].finish_reason == FINISH_ERROR


async def test_progress_between_tool_requests_keeps_both(cli, monkeypatch):
    events = [
        _init(),
        _asks("git_status"),
        _step("progress"),
        _asks("file_read", {"path": "a.py"}),
        _result(),
    ]
    _spawn_with_tools(monkeypatch, _Process(events))
    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)
    assert _calls(chunks) == [("git_status", "{}"), ("file_read", '{"path": "a.py"}')]


async def test_progress_does_not_extend_the_tool_collection_window(cli, monkeypatch):
    from types import SimpleNamespace

    process = _Process(
        [_init(), _asks("git_status"), _step("progress"), _step("progress")], hang=True
    )
    _spawn_with_tools(monkeypatch, process)
    monkeypatch.setattr(agy, "_MORE_CALLS_WITHIN", 1.0)
    # The clock is read for the sign-in check and the CLI's start and
    # ready times before the tool window opens, then to close it.
    ticks = iter([0.0, 0.0, 0.0, 0.0, 1.1])
    monkeypatch.setattr(agy, "time", SimpleNamespace(monotonic=lambda: next(ticks)))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _calls(chunks) == [("git_status", "{}")]
    assert process.killed
    assert b"progress" in await process.stdout.read()


async def test_a_used_up_allowance_after_a_tool_request_passes_no_tool_on(cli, monkeypatch):
    from polyglot_ai.core.ai.models import FINISH_ERROR

    events = [
        _init(),
        _turn_done(input_tokens=16000, output_tokens=110),
        _asks("file_read", {"path": "README.md"}),
        _result(status="ERROR", error="RESOURCE_EXHAUSTED: quota exceeded for this week"),
    ]
    _spawn_with_tools(monkeypatch, _Process(events))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert not any(chunk.tool_calls for chunk in chunks)
    assert chunks[-1].finish_reason == FINISH_ERROR
    assert not any(chunk.finish_reason == "tool_calls" for chunk in chunks)


async def test_a_cli_that_exits_with_a_failure_after_a_tool_request_passes_no_tool_on(
    cli, monkeypatch
):
    from polyglot_ai.core.ai.models import FINISH_ERROR

    events = [_init(), _turn_done(), _asks("file_read", {"path": "README.md"})]
    process = _Process(events, returncode=1, stderr=b"panic: lost connection")
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert not any(chunk.tool_calls for chunk in chunks)
    assert chunks[-1].finish_reason == FINISH_ERROR


async def test_a_cli_that_just_ends_after_a_tool_request_passes_no_tool_on(cli, monkeypatch):
    """It left by itself, exit code 0, without ever giving a result."""
    from polyglot_ai.core.ai.models import FINISH_ERROR

    events = [_init(), _turn_done(), _asks("file_read", {"path": "README.md"})]
    _spawn_with_tools(monkeypatch, _Process(events))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert not any(chunk.tool_calls for chunk in chunks)
    assert chunks[-1].finish_reason == FINISH_ERROR


async def test_a_failed_exit_after_a_good_result_still_passes_no_tool_on(cli, monkeypatch):
    """Asked for a tool, reported success, then exited with a failure."""
    from polyglot_ai.core.ai.models import FINISH_ERROR

    events = [
        _init(),
        _turn_done(),
        _asks("file_read", {"path": "README.md"}),
        _result("I could not read the file."),
    ]
    _spawn_with_tools(monkeypatch, _Process(events, returncode=3, stderr=b"crashed"))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert not any(chunk.tool_calls for chunk in chunks)
    assert not any(chunk.finish_reason == "tool_calls" for chunk in chunks)
    assert chunks[-1].finish_reason == FINISH_ERROR


async def test_what_the_cli_prints_after_its_result_changes_nothing(cli, monkeypatch):
    events = [
        _init(),
        _turn_done(),
        _asks("file_read", {"path": "README.md"}),
        _result("I could not read the file."),
        _text("stray"),
        _asks("git_status"),
    ]
    _spawn_with_tools(monkeypatch, _Process(events))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _calls(chunks) == [("file_read", '{"path": "README.md"}')]
    assert "stray" not in _said(chunks)
    assert chunks[-1].finish_reason == "tool_calls"


async def test_a_text_reply_ends_with_stop(cli, monkeypatch):
    _spawn(monkeypatch, _Process([_init(), _text("Done."), _result("Done.")]))

    chunks = await _chat(GeminiOAuthClient(EventBus()))

    assert [c.finish_reason for c in chunks if c.finish_reason] == ["stop"]


async def test_a_run_that_finished_in_good_order_passes_its_tool_request_on(cli, monkeypatch):
    """The CLI refused the tool, as it always does, and ended normally."""
    events = [
        _init(),
        _turn_done(),
        _asks("file_read", {"path": "README.md"}),
        _result("I could not read the file."),
    ]
    _spawn_with_tools(monkeypatch, _Process(events))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _calls(chunks) == [("file_read", '{"path": "README.md"}')]
    assert chunks[-1].finish_reason == "tool_calls"


async def test_stopping_the_cli_once_the_requests_are_read_is_not_a_failure(cli, monkeypatch):
    """The usual case: nothing more comes, the app stops the CLI itself."""
    process = _Process([_init(), _turn_done(), _asks("git_status")], hang=True)
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _calls(chunks) == [("git_status", "{}")]
    assert chunks[-1].finish_reason == "tool_calls"
    assert process.killed


@pytest.mark.parametrize(
    ("with_tools", "updates", "on_time"),
    [
        pytest.param(False, 6, False, id="continuous progress"),
        pytest.param(True, 6, False, id="pending tools"),
        pytest.param(True, 2, True, id="normal exit"),
    ],
)
async def test_exit_deadline_runs_from_first_result(cli, monkeypatch, with_tools, updates, on_time):
    from types import SimpleNamespace

    _starts_the_cli()
    now = 0.0
    monkeypatch.setattr(agy, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(agy, "_EXIT_TIMEOUT", 180)
    waits = []
    wait_for = asyncio.wait_for

    async def record_wait(awaitable, timeout):
        if timeout is not None and timeout > 30:
            waits.append(timeout)
        return await wait_for(awaitable, timeout)

    monkeypatch.setattr(agy.asyncio, "wait_for", record_wait)

    def make_process():
        events = [_init()]
        if with_tools:
            events.append(_asks("git_status"))
        events.append(_result("Done."))
        events.extend([_step("progress")] * updates)
        if with_tools:
            # Even a repeated result must not start a fresh exit window.
            events.insert(4, _result("Done."))
        process = _Process(events)
        read = process.stdout.readline

        async def readline():
            nonlocal now
            line = await read()
            if b'"progress"' in line:
                now += 40
            return line

        process.stdout.readline = readline
        return process

    # A timed-out tool batch can be retried once, each run with its own deadline.
    processes = [make_process(), make_process()]
    starts = _spawn_each(monkeypatch, *processes)
    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS if with_tools else None)

    # Each update costs 40 seconds. The duplicate result at t=40 costs
    # no time and must leave the same 140 seconds for the next read.
    expected = [180, 140, 140, 100] if with_tools else [180, 140, 100]
    assert waits[: len(expected)] == expected
    if on_time:
        assert len(starts) == 1 and not processes[0].killed
        assert chunks[-1].finish_reason == "tool_calls"
        assert _calls(chunks) == [("git_status", "{}")]
    else:
        assert starts and all(p.killed for p in processes[: len(starts)])
        assert chunks[-1].error_kind == "timeout"
        assert not any(c.tool_calls for c in chunks)


async def test_exit_timeout_after_success_discards_pending_tools(cli, monkeypatch):
    from polyglot_ai.core.ai.models import FINISH_ERROR

    monkeypatch.setattr(agy, "_EXIT_TIMEOUT", 0.1)
    process = _Process([_init(), _turn_done(), _asks("git_status"), _result("Done.")], hang=True)
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert process.killed
    assert not any(chunk.tool_calls for chunk in chunks)
    assert chunks[-1].finish_reason == FINISH_ERROR


@pytest.mark.parametrize("response", ["", "I could not run git status."], ids=["empty", "refusal"])
async def test_tool_only_success_ignores_cli_result_text(cli, monkeypatch, response):
    events = [_init(), _turn_done(), _asks("git_status"), _result(response)]
    _spawn_with_tools(monkeypatch, _Process(events))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _said(chunks) == ""
    assert _calls(chunks) == [("git_status", "{}")]
    assert chunks[-1].finish_reason == "tool_calls"


# ── Where a run's time went ──────────────────────────────────────────


async def test_each_run_leaves_one_line_saying_where_its_time_went(cli, monkeypatch, caplog):
    _spawn(monkeypatch, _Process([_init(), _text("Done."), _result("Done.")]))

    with caplog.at_level("INFO", logger=agy.logger.name):
        await _chat(GeminiOAuthClient(EventBus()))

    lines = [r.getMessage() for r in caplog.records if "for a" in r.getMessage()]
    assert len(lines) == 1
    assert "gemini-4-neon-xhigh" in lines[0]
    assert "CLI ready at" in lines[0] and "first output at" in lines[0] and "result at" in lines[0]
    assert "retries: 0" in lines[0]
    # Timings and sizes only: nothing anybody wrote.
    assert "private text" not in caplog.text and "Done." not in caplog.text


async def test_error_updates_do_not_imply_a_retry(cli, monkeypatch, caplog):
    events = [
        _init(),
        _step("error_message", "ACTIVE"),
        _step("error_message"),
        _step("error_message"),
        _text("Done."),
        _result("Done."),
    ]
    _spawn(monkeypatch, _Process(events))

    with caplog.at_level("INFO", logger=agy.logger.name):
        chunks = await _chat(GeminiOAuthClient(EventBus()))

    assert _said(chunks) == "Done."
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "error_message" in warnings[0]
    assert "error steps: 1, retries: 0" in caplog.text


def test_only_explicit_retry_steps_count_and_updates_are_deduplicated(caplog):
    timing = agy._Timing("model", 1024, False)
    with caplog.at_level("INFO", logger=agy.logger.name):
        timing.heard(_step("progress"))
        timing.heard(_step("error_message", "ACTIVE", step_id=0))
        timing.heard(_step("retry", "ACTIVE", step_id=1))
        timing.heard(_step("error_message", step_id=0))
        timing.heard(_step("retry", step_id=1))
        timing.heard(_step("error_message", step_id=2))
        timing.report()
    assert "error steps: 2, retries: 1" in caplog.text
    assert "progress" not in caplog.text


def test_unknown_steps_are_not_retries(caplog):
    timing = agy._Timing("model", 1024, False)
    with caplog.at_level("INFO", logger=agy.logger.name):
        timing.heard(_step("progress"))
        timing.heard(_step(""))
        timing.report()
    assert "error steps: 0, retries: 0" in caplog.text
    assert not any(r.levelname == "WARNING" for r in caplog.records)


def test_final_silence_without_another_event_is_included(caplog):
    clock = iter([0.0, 1.0, 181.0])
    timing = agy._Timing("model", 1024, False, clock=lambda: next(clock))
    with caplog.at_level("INFO", logger=agy.logger.name):
        timing.heard(_init())
        timing.report()
    assert "180s silent" in caplog.text


def test_a_long_silence_from_the_cli_is_noted(caplog):
    clock = iter([0.0, 1.0, 61.0, 62.0, 63.0])
    timing = agy._Timing("gemini-4-neon-xhigh", 2048, True, clock=lambda: next(clock))

    with caplog.at_level("INFO", logger=agy.logger.name):
        timing.heard(_init())  # 1s in
        timing.heard(_text("Done."))  # a minute later
        timing.heard(_result("Done."))
        timing.report()

    said = [r.getMessage() for r in caplog.records]
    assert any(
        "nothing from Antigravity for 60s, then step_update agent_response" in m for m in said
    )
    summary = said[-1]
    assert "63.0s for a 2 KB prompt with tools" in summary
    assert "CLI ready at 1.0s, first output at 61.0s, result at 62.0s" in summary
    assert "60s silent" in summary


async def test_a_run_that_fails_still_leaves_its_line(cli, monkeypatch, caplog):
    _spawn(monkeypatch, _Process([_init(), _result(status="ERROR", error="quota")]))

    with caplog.at_level("INFO", logger=agy.logger.name):
        await _chat(GeminiOAuthClient(EventBus()))

    assert any("for a" in r.getMessage() and "prompt" in r.getMessage() for r in caplog.records)


# ── A CLI started ahead of the next prompt ───────────────────────────


@pytest.fixture
def ahead(monkeypatch, request):
    """A CLI is started ahead as the app does it, for an account Antigravity names."""
    monkeypatch.setattr(GeminiOAuthClient, "warm_up", _START_AHEAD)
    if "cli" in request.fixturenames:
        request.getfixturevalue("cli").who = "first@example.com"


class _Waiting(_Process):
    """Like the real CLI: says it is ready, then nothing until it is given a prompt."""

    def __init__(self, events, *, mode="strict", **kw):
        super().__init__([_init(mode)], hang=True, **kw)
        self._after = events
        write = self.stdin.write

        def given(data: bytes) -> None:
            write(data)
            for event in self._after:
                self.stdout.feed_data(json.dumps(event).encode() + b"\n")
            self.stdout.feed_eof()

        self.stdin.write = given

    def die(self, returncode=1) -> None:
        self.returncode = returncode
        self.stdout.feed_eof()


def _spawn_each(monkeypatch, *processes):
    """Each start of the CLI gets the next of ``processes``. Returns the starts made."""
    _starts_the_cli()
    waiting = list(processes)
    starts: list[tuple] = []

    async def spawn(*args, cwd=None, env=None, **kw):
        starts.append(args)
        return waiting.pop(0)

    monkeypatch.setattr(agy.asyncio, "create_subprocess_exec", spawn)
    return starts


async def _turns() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def _settle() -> None:
    """Let what was set going finish, the sign-in check for a CLI started ahead included."""
    await _turns()
    checks = [t for t in asyncio.all_tasks() if t.get_name() == "gemini-sign-in-check"]
    await asyncio.gather(*checks, return_exceptions=True)
    await _turns()


async def test_a_cli_started_ahead_is_the_one_given_the_next_prompt(cli, monkeypatch, ahead):
    first = _Waiting([_text("Hello."), _result("Hello.")])
    after = _Waiting([])
    starts = _spawn_each(monkeypatch, first, after)
    client = GeminiOAuthClient(EventBus())

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    # Started and waiting, and told nothing yet.
    assert len(starts) == 1 and first.stdin.data == b"" and not first.killed

    chunks = await _chat(client, tools=_APP_TOOLS)

    assert _said(chunks) == "Hello."
    assert chunks[-1].finish_reason == "stop"
    assert "private text" in first.stdin.data.decode()
    await _settle()
    # That reply needed no start of its own, and the next has one waiting.
    assert len(starts) == 2 and after.stdin.data == b""
    client.release()
    await _settle()
    assert after.killed


async def test_the_one_started_ahead_runs_in_the_same_sandbox_with_the_same_rules(
    cli, monkeypatch, ahead
):
    cold = _spawn_each(monkeypatch, _Process([_init(), _text("Hi."), _result("Hi.")]))
    monkeypatch.setattr(GeminiOAuthClient, "warm_up", lambda *args, **kwargs: None)
    await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)
    monkeypatch.setattr(GeminiOAuthClient, "warm_up", _START_AHEAD)
    warm = _spawn_each(monkeypatch, _Waiting([]))
    client = GeminiOAuthClient(EventBus())

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    assert warm[0] == cold[0]  # the same command, flag for flag
    client.release()
    await _settle()


async def test_a_cli_that_started_wrongly_is_never_given_the_prompt(cli, monkeypatch, ahead):
    """Checked before it is handed anything, the same as one started on the spot."""
    wrong = _Waiting([_text("Hello."), _result("Hello.")], mode="always-proceed")
    again = _Waiting([_text("Hello."), _result("Hello.")], mode="always-proceed")
    starts = _spawn_each(monkeypatch, wrong, again)
    client = GeminiOAuthClient(EventBus())

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    chunks = await _chat(client, tools=_APP_TOOLS)

    assert "approve every tool action" in chunks[-1].delta_content
    assert wrong.stdin.data == b"" and again.stdin.data == b""
    assert wrong.killed and len(starts) == 2


async def test_one_that_ended_while_waiting_is_replaced_not_used(cli, monkeypatch, ahead):
    gone = _Waiting([])
    fresh = _Waiting([_text("Hello."), _result("Hello.")])
    starts = _spawn_each(monkeypatch, gone, fresh, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    gone.die()
    chunks = await _chat(client, tools=_APP_TOOLS)

    assert _said(chunks) == "Hello."
    assert gone.stdin.data == b"" and "private text" in fresh.stdin.data.decode()
    await _settle()
    assert len(starts) == 3
    client.release()
    await _settle()


@pytest.mark.parametrize("what", ["model", "tools"])
async def test_one_started_for_something_else_is_not_used_for_this(cli, monkeypatch, ahead, what):
    other = _Waiting([])
    mine = _Waiting([_text("Hello."), _result("Hello.")])
    starts = _spawn_each(monkeypatch, other, mine, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    if what == "model":
        client.warm_up("gemini-4-hydrogen-low", _APP_TOOLS)
    else:
        client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS[:1])
    await _settle()

    chunks = await _chat(client, tools=_APP_TOOLS)

    assert _said(chunks) == "Hello."
    assert other.stdin.data == b""  # a prompt never goes to a CLI started for another
    assert "private text" in mine.stdin.data.decode()
    await _settle()
    if what == "model":
        # The chat said it is on another model. This reply starts
        # nothing, and the one waiting for that model is left to it.
        assert not other.killed and len(starts) == 2
    else:
        # The chat's own model, with other tools than it had said: these
        # are its tools now, and the next CLI is started for them.
        assert other.killed and len(starts) == 3
    client.release()
    await _settle()
    assert other.killed


async def test_a_request_without_tools_leaves_the_chats_cli_alone(cli, monkeypatch, ahead):
    """Naming a conversation, say, must not cost the chat its head start."""
    chats = _Waiting([])
    side = _Process([_init(), _text("A title"), _result("A title")])
    starts = _spawn_each(monkeypatch, chats, side)
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    await _chat(client)

    assert len(starts) == 2  # its own start, and none started after it
    assert not chats.killed and chats.stdin.data == b""
    client.release()
    await _settle()


async def test_asking_twice_for_the_same_starts_one(cli, monkeypatch, ahead):
    starts = _spawn_each(monkeypatch, _Waiting([]), _Waiting([]))
    client = GeminiOAuthClient(EventBus())

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    assert len(starts) == 1
    client.release()
    await _settle()


async def test_signing_out_stops_the_one_waiting(cli, monkeypatch, ahead):
    waiting = _Waiting([])
    _spawn_each(monkeypatch, waiting)
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    client.logout()
    await _settle()

    assert waiting.killed and waiting.stdin.data == b""
    # And none is started while signed out.
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    assert client._warm is None


async def test_one_nobody_used_is_stopped_after_a_while(cli, monkeypatch, ahead):
    monkeypatch.setattr(agy, "_WARM_FOR", 0.01)
    waiting = _Waiting([])
    _spawn_each(monkeypatch, waiting)
    client = GeminiOAuthClient(EventBus())

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _until(lambda: waiting.killed, "the unused CLI to be stopped")

    assert client._warm is None


async def test_the_tool_listing_lasts_as_long_as_the_cli_waiting_for_it(cli, monkeypatch, ahead):
    seen = _spawn_with_tools(monkeypatch, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    # The stand-in CLI asks the listing twice as it starts, from a
    # worker thread: wait for those, not just for the loop to turn.
    await _until(lambda: "without_token" in seen, "the CLI starting")
    await _settle()
    token = seen["servers"]["mcpServers"]["app"]["headers"]["Authorization"]

    assert (await _post(seen["url"], token, "tools/list"))[0] == 200

    client.release()
    await asyncio.gather(*client._closing)  # stopped, not just told to stop
    with pytest.raises(OSError):
        await _post(seen["url"], token, "tools/list")


def test_starting_ahead_never_raises_where_it_cannot_be_done(cli, monkeypatch, ahead):
    """Called from a button click with no event loop running, among other places."""
    client = GeminiOAuthClient(EventBus())

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)

    assert client._warm is None
    client.release()


async def test_nothing_is_started_ahead_when_not_signed_in(monkeypatch, tmp_path, ahead):
    monkeypatch.setattr(agy, "_DISABLED", tmp_path / "disabled")
    monkeypatch.setattr(agy.shutil, "which", lambda name: None)
    starts = _spawn_each(monkeypatch)
    client = GeminiOAuthClient(EventBus(), check=False)

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    assert starts == [] and client._warm is None


async def test_the_log_says_when_the_cli_was_started_ahead(cli, monkeypatch, ahead, caplog):
    _spawn_each(monkeypatch, _Waiting([_text("Hello."), _result("Hello.")]), _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    with caplog.at_level("INFO", logger=agy.logger.name):
        await _chat(client, tools=_APP_TOOLS)

    assert any(
        "CLI started" in r.getMessage() and "ahead" in r.getMessage() for r in caplog.records
    )
    client.release()
    await _settle()


async def test_a_provider_that_is_replaced_stops_its_waiting_cli(cli, monkeypatch, ahead):
    from polyglot_ai.core.ai.provider_manager import ProviderManager

    waiting = _Waiting([])
    _spawn_each(monkeypatch, waiting)
    manager = ProviderManager()
    old = GeminiOAuthClient(EventBus())
    manager.register(old)
    old.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    manager.register(GeminiOAuthClient(EventBus()))
    await _settle()

    assert waiting.killed


# ── The one started ahead belongs to one sign-in ─────────────────────

_REPLY = [_text("Hello."), _result("Hello.")]


class _Starting(_Process):
    """A CLI still signing in: it has said nothing yet. ``ready()`` lets it finish."""

    def __init__(self, events=()):
        super().__init__([], hang=True)
        self._after = list(events)
        write = self.stdin.write

        def given(data: bytes) -> None:
            write(data)
            for event in self._after:
                self.stdout.feed_data(json.dumps(event).encode() + b"\n")
            self.stdout.feed_eof()

        self.stdin.write = given

    def ready(self) -> None:
        self.stdout.feed_data(json.dumps(_init()).encode() + b"\n")


async def _until(true, what: str) -> None:
    """Wait for something that takes a worker thread, not just a turn of the loop."""
    for _ in range(500):
        if true():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"never happened: {what}")


@pytest.mark.parametrize("found_by", ["the next message", "a status check"])
@pytest.mark.parametrize("state", ["waiting", "starting"])
async def test_a_cli_started_as_one_google_account_is_never_given_another_accounts_prompt(
    cli, monkeypatch, ahead, found_by, state
):
    """It signed in when it started, and stays signed in as that account."""
    cli.who = "first@example.com"
    theirs = _Waiting(_REPLY) if state == "waiting" else _Starting(_REPLY)
    mine = _Waiting(_REPLY)
    starts = _spawn_each(monkeypatch, theirs, mine, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    assert len(starts) == 1

    cli.who = "second@example.com"  # Antigravity was signed in as someone else
    if found_by == "a status check":
        await client.refresh()
        await _settle()
        assert theirs.killed and client._warm is None
    chunks = await _chat(client, tools=_APP_TOOLS)

    assert _said(chunks) == "Hello."
    assert theirs.stdin.data == b"" and theirs.killed
    assert "private text" in mine.stdin.data.decode()
    client.release()
    await _settle()


async def test_the_same_account_keeps_the_cli_started_for_it(cli, monkeypatch, ahead):
    """Checking the sign-in is not what stops it: only a change is."""
    cli.who = "first@example.com"
    waiting = _Waiting(_REPLY)
    starts = _spawn_each(monkeypatch, waiting, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    assert client._warm.vouched  # Antigravity was asked while it started
    await client.refresh()
    await _settle()
    assert not waiting.killed
    checks = cli.ran("login", "--status")
    chunks = await _chat(client, tools=_APP_TOOLS)

    assert _said(chunks) == "Hello." and "private text" in waiting.stdin.data.decode()
    # Asked again before the prompt was handed over, waiting CLI or not.
    assert cli.ran("login", "--status") == checks + 1
    await _settle()
    assert len(starts) == 2
    client.release()
    await _settle()


async def test_a_status_check_that_finds_nobody_signed_in_stops_the_one_waiting(
    cli, monkeypatch, ahead
):
    waiting = _Waiting(_REPLY)
    starts = _spawn_each(monkeypatch, waiting)
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    cli.signed_in = False
    assert not await client.refresh()
    await _settle()

    assert waiting.killed and waiting.stdin.data == b"" and client._warm is None
    # And a message sent now reaches no CLI at all.
    chunks = await _chat(client, tools=_APP_TOOLS)
    assert "Not signed in" in chunks[-1].delta_content
    assert len(starts) == 1 and waiting.stdin.data == b""


async def test_signed_out_between_check_and_prompt_the_one_waiting_is_not_used(
    cli, monkeypatch, ahead
):
    """Found signed out by the check made for the message itself."""
    waiting = _Waiting(_REPLY)
    starts = _spawn_each(monkeypatch, waiting)
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    cli.signed_in = False
    chunks = await _chat(client, tools=_APP_TOOLS)
    await _settle()

    assert "Not signed in" in chunks[-1].delta_content
    assert waiting.killed and waiting.stdin.data == b"" and len(starts) == 1


async def test_a_check_overtaken_by_a_newer_one_does_not_vouch_for_the_one_waiting(
    cli, monkeypatch, ahead
):
    """Its own answer was thrown away, so it knows nothing new about the account."""
    import threading

    waiting = _Waiting(_REPLY)
    fresh = _Waiting(_REPLY)
    starts = _spawn_each(monkeypatch, waiting, fresh, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    held = threading.Event()
    asked: list[int] = []
    real = agy._sign_in

    def slow_then_quick():
        asked.append(1)
        if len(asked) == 1:
            assert held.wait(5)  # the message's own check, still out
        return real()

    monkeypatch.setattr(agy, "_sign_in", slow_then_quick)
    reply = asyncio.create_task(_chat(client, tools=_APP_TOOLS))
    try:
        await _until(lambda: asked, "the message's sign-in check")
        newer = asyncio.create_task(client.refresh())  # Settings, say
        await _until(lambda: len(asked) == 2, "the newer check")
    finally:
        held.set()
    await newer
    chunks = await reply

    assert _said(chunks) == "Hello."
    assert waiting.stdin.data == b"" and "private text" in fresh.stdin.data.decode()
    assert len(starts) >= 2
    client.release()
    await _settle()


@pytest.mark.parametrize("started", ["for this message", "ahead of it"])
@pytest.mark.parametrize(
    "ended_by", ["Disconnect", "Disconnect elsewhere", "a status check", "another account"]
)
async def test_a_sign_in_that_ends_while_the_cli_starts_withholds_the_prompt(
    cli, monkeypatch, ahead, started, ended_by
):
    """Starting takes seconds. The message already sent must not follow it in."""
    cli.who = "first@example.com"
    slow = _Starting(_REPLY)
    starts = _spawn_each(monkeypatch, slow)
    client = GeminiOAuthClient(EventBus())
    if started == "ahead of it":
        client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
        await _settle()
        assert len(starts) == 1

    reply = asyncio.create_task(_chat(client, tools=_APP_TOOLS))
    # Past its sign-in check, and waiting for the CLI to say it is ready.
    await _until(lambda: starts and client._warm is None, "the message reaching the CLI")
    await _settle()
    assert not reply.done()

    if ended_by == "Disconnect":
        client.logout()
    elif ended_by == "Disconnect elsewhere":
        # Another object for the same sign-in: only the marker is shared.
        GeminiOAuthClient(EventBus(), check=False).logout()
    elif ended_by == "a status check":
        cli.signed_in = False
        await client.refresh()
    else:
        cli.who = "second@example.com"
        await client.refresh()
    slow.ready()
    chunks = await reply
    await _settle()

    assert slow.stdin.data == b"" and slow.killed
    assert _said(chunks[:-1]) == ""
    assert chunks[-1].finish_reason == "error"
    said = chunks[-1].delta_content
    assert ("sign-in changed" if ended_by == "another account" else "Not signed in") in said
    assert len(starts) == 1 and client._warm is None


# ── A reply that ends does not undo what the chat did meanwhile ─────


async def _first_words(stream) -> list:
    """Read a reply as far as its first text, leaving the rest unread."""
    chunks = []
    async for chunk in stream:
        chunks.append(chunk)
        if chunk.delta_content:
            return chunks
    raise AssertionError("the reply ended without text")


def _stream(client, model="gemini-4-neon-xhigh", tools=_APP_TOOLS):
    return client.stream_chat(
        [{"role": "user", "content": "private text"}], model=model, tools=tools
    )


async def test_a_reply_ending_after_the_chat_left_this_provider_starts_no_cli(
    cli, monkeypatch, ahead
):
    first = _Waiting(_REPLY)
    step = _Process([_init(), *_REPLY])
    starts = _spawn_each(monkeypatch, first, step, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    stream = _stream(client)
    chunks = await _first_words(stream)

    client.release()  # the chat moved to another provider, mid-reply
    chunks += [chunk async for chunk in stream]
    await _settle()

    assert _said(chunks) == "Hello." and chunks[-1].finish_reason == "stop"
    assert len(starts) == 1 and client._warm is None

    # A task still running on it gets its replies, each from a CLI of
    # its own, and still none is left waiting afterwards.
    assert _said(await _chat(client, tools=_APP_TOOLS)) == "Hello."
    await _settle()
    assert len(starts) == 2 and client._warm is None


async def test_coming_back_to_this_provider_starts_it_ahead_again(cli, monkeypatch, ahead):
    starts = _spawn_each(monkeypatch, _Waiting(_REPLY), _Waiting(_REPLY), _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    client.release()
    await _settle()

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    await _chat(client, tools=_APP_TOOLS)
    await _settle()

    assert len(starts) == 3 and client._warm is not None
    client.release()
    await _settle()


@pytest.mark.parametrize("changed", ["model", "tools"])
async def test_a_reply_ending_after_the_chat_changed_model_leaves_the_new_ones_cli(
    cli, monkeypatch, ahead, changed
):
    old = _Waiting(_REPLY)
    new = _Waiting([])
    starts = _spawn_each(monkeypatch, old, new, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    stream = _stream(client)
    chunks = await _first_words(stream)

    # The chat moved on while the reply was still being written.
    if changed == "model":
        client.warm_up("gemini-4-hydrogen-medium", _APP_TOOLS)
    else:
        client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS[:1])
    await _settle()
    wanted = client._warm
    chunks += [chunk async for chunk in stream]
    await _settle()

    assert _said(chunks) == "Hello."
    assert len(starts) == 2 and not new.killed and new.stdin.data == b""
    assert client._warm is wanted and wanted.usable
    client.release()
    await _settle()
    assert new.killed


async def test_signing_in_again_does_not_need_the_model_picked_again(cli, monkeypatch, ahead):
    """Disconnect stops the CLI. It does not mean the chat chose another provider."""
    starts = _spawn_each(monkeypatch, _Waiting([]), _Process([_init(), *_REPLY]), _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    client.logout()
    await _settle()

    agy._DISABLED.unlink()  # signed in again from Settings
    await client.refresh()
    assert _said(await _chat(client, tools=_APP_TOOLS)) == "Hello."
    await _settle()

    assert len(starts) == 3 and client._warm is not None
    client.release()
    await _settle()


# ── A start that fails leaves nothing behind ────────────────────────


@pytest.mark.parametrize("how", ["refused", "exited", "could not run"])
async def test_a_start_ahead_that_fails_takes_everything_down_at_once(cli, monkeypatch, ahead, how):
    """Not at the next message, at Disconnect, or ten minutes later."""
    if how == "refused":
        process = _Waiting(_REPLY, mode="always-proceed")  # permissions not as told
    else:
        process = _Process([], returncode=3, stderr=b"boom")
    seen = _spawn_with_tools(monkeypatch, process)
    if how == "could not run":
        spawn = agy.asyncio.create_subprocess_exec

        async def fail(*args, **kw):
            await spawn(*args, **kw)
            raise OSError("no such sandbox")

        monkeypatch.setattr(agy.asyncio, "create_subprocess_exec", fail)
    client = GeminiOAuthClient(EventBus())

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    run = client._warm
    await _until(run._starting.done, "the start failing")
    await _settle()

    # While it was starting, the listing answered and its folder existed.
    assert seen["listed"][0] == 200 and seen["cwd"]
    token = seen["servers"]["mcpServers"]["app"]["headers"]["Authorization"]
    with pytest.raises(OSError):
        await _post(seen["url"], token, "tools/list")  # the listing is closed
    assert not Path(seen["cwd"]).exists()  # its folder is gone
    assert run._prompt.cancelled()  # and nothing can be written to it
    assert process.stdin.data == b""
    if how == "refused":
        assert process.killed
    # The provider is not holding it, or a timer for it, either.
    assert client._warm is None and client._warm_timer is None and not run.usable


async def test_a_reply_whose_cli_fails_to_start_takes_everything_down_too(cli, monkeypatch):
    seen = _spawn_with_tools(monkeypatch, _Waiting(_REPLY, mode="always-proceed"))

    chunks = await _chat(GeminiOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert "approve every tool action" in chunks[-1].delta_content
    token = seen["servers"]["mcpServers"]["app"]["headers"]["Authorization"]
    with pytest.raises(OSError):
        await _post(seen["url"], token, "tools/list")
    assert not Path(seen["cwd"]).exists()


# ── Who the one started ahead signed in as ──────────────────────────


async def test_nothing_is_kept_waiting_for_an_account_antigravity_does_not_name(
    cli, monkeypatch, ahead
):
    """With no name to compare, a change of account could not be seen."""
    cli.who = ""
    starts = _spawn_each(monkeypatch, _Process([_init(), *_REPLY]))
    client = GeminiOAuthClient(EventBus())

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    assert starts == [] and client._warm is None

    assert _said(await _chat(client, tools=_APP_TOOLS)) == "Hello."
    await _settle()
    assert len(starts) == 1 and client._warm is None


async def test_a_cli_started_while_another_account_was_signed_in_is_stopped(
    cli, monkeypatch, ahead
):
    """What the app last heard can be minutes old. The CLI signs in as who is there now."""
    processes = [_Waiting(_REPLY), _Waiting(_REPLY), _Waiting([])]
    starts = _spawn_each(monkeypatch, *processes)
    client = GeminiOAuthClient(EventBus())  # heard: first@example.com
    cli.who = "second@example.com"  # changed since, and the app has not asked

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    # Stopped, whether or not it had got as far as running.
    theirs = processes[: len(starts)]
    assert client._warm is None and all(p.killed for p in theirs)
    cli.who = "first@example.com"  # and back, before the next message
    mine = processes[len(starts)]
    assert _said(await _chat(client, tools=_APP_TOOLS)) == "Hello."
    assert all(p.stdin.data == b"" for p in theirs)
    assert "private text" in mine.stdin.data.decode()
    client.release()
    await _settle()


async def test_being_asked_after_the_cli_was_ready_does_not_say_who_it_signed_in_as(
    cli, monkeypatch, ahead
):
    """Only an answer from while it was starting vouches for it."""
    import threading

    theirs = _Waiting(_REPLY)
    mine = _Waiting(_REPLY)
    starts = _spawn_each(monkeypatch, theirs, mine, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    held = threading.Event()
    asked: list[int] = []
    real = agy._sign_in

    def first_never_answers_in_time():
        asked.append(1)
        if len(asked) == 1:
            assert held.wait(5)
        return real()

    monkeypatch.setattr(agy, "_sign_in", first_never_answers_in_time)
    try:
        client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
        await _until(lambda: asked and client._warm.ready_at is not None, "the CLI being ready")
        assert not client._warm.vouched

        chunks = await _chat(client, tools=_APP_TOOLS)  # asks again, now, and hears the same
    finally:
        held.set()

    assert _said(chunks) == "Hello."
    assert theirs.stdin.data == b"" and theirs.killed
    assert "private text" in mine.stdin.data.decode() and len(starts) >= 2
    client.release()
    await _settle()


@pytest.mark.parametrize("waiting", [True, False])
async def test_a_prompt_that_cannot_be_sent_starts_and_takes_nothing(
    cli, monkeypatch, ahead, waiting
):
    """Found out before a CLI is taken or started, so none is left running for it."""
    kept = _Waiting(_REPLY)
    starts = _spawn_each(monkeypatch, kept, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    if waiting:
        client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
        await _settle()
    was = client._warm

    undecodable = [{"role": "user", "content": "read caf\udce9.txt"}]
    chunks = await _chat(client, tools=_APP_TOOLS, messages=undecodable)
    await _settle()

    assert chunks[-1].finish_reason == "error"
    assert len(starts) == (1 if waiting else 0)
    assert kept.stdin.data == b"" and not kept.killed
    assert client._warm is was and (was is None or was.usable)
    client.release()
    await _settle()


async def test_a_sign_in_check_on_a_worker_thread_still_stops_the_one_waiting(
    cli, monkeypatch, ahead
):
    """``reload_tokens`` blocks, so it is run off the event loop."""
    import gc
    import warnings

    waiting = _Waiting(_REPLY)
    _spawn_each(monkeypatch, waiting)
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    cli.signed_in = False
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await asyncio.to_thread(client.reload_tokens)
        await _settle()
        await asyncio.gather(*client._closing)
        gc.collect()

    assert waiting.killed and waiting.stdin.data == b"" and client._warm is None
    assert not [w for w in caught if "never awaited" in str(w.message)]


# ── The chat's tools changed while a reply was being written ────────


async def test_a_reply_ending_does_not_start_a_cli_for_tools_the_chat_has_left(
    cli, monkeypatch, ahead
):
    """Even when the one for the new tools failed to start: the old set is not next."""
    old = _Waiting(_REPLY)
    failed = _Waiting([], mode="always-proceed")
    cold = _Process([_init(), *_REPLY])
    after = _Waiting([])
    starts = _spawn_each(monkeypatch, old, failed, cold, after)
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    stream = _stream(client)
    chunks = await _first_words(stream)

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS[:1])  # an MCP server went away
    await _until(lambda: client._warm is None, "the new one failing to start")
    chunks += [chunk async for chunk in stream]
    await _settle()

    assert _said(chunks) == "Hello."
    assert len(starts) == 2 and client._warm is None  # nothing for the old tools

    # The next message has the new tools, and after it one waits for them.
    assert _said(await _chat(client, tools=_APP_TOOLS[:1])) == "Hello."
    await _settle()
    assert len(starts) == 4 and client._warm is not None and not after.killed
    assert client._warm.key == agy._run_key(
        "/bin/agy",
        "gemini-4-neon-xhigh",
        [tool for tool in agy._exposed_tools(_APP_TOOLS[:1], prefix="")[0]],
    )
    client.release()
    await _settle()


async def test_disconnecting_through_another_object_keeps_the_waiting_cli_from_a_prompt(
    cli, monkeypatch, ahead
):
    """Settings may sign out through an object of its own: the marker is what is shared."""
    waiting = _Waiting(_REPLY)
    starts = _spawn_each(monkeypatch, waiting)
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    GeminiOAuthClient(EventBus(), check=False).logout()
    chunks = await _chat(client, tools=_APP_TOOLS)
    await _settle()

    assert "Not signed in" in chunks[-1].delta_content
    assert waiting.stdin.data == b"" and waiting.killed and len(starts) == 1


# ── Off Linux ───────────────────────────────────────────────────────


class _AnotherSystem:
    """``sys`` as the provider sees it on macOS: everything else is the real thing."""

    platform = "darwin"

    def __getattr__(self, name):
        import sys

        return getattr(sys, name)


async def test_off_linux_the_google_sign_in_says_so_and_starts_no_cli(cli, monkeypatch, ahead):
    """The sandbox is Linux's. Without it the CLI is not run at all."""
    monkeypatch.setattr(agy, "sys", _AnotherSystem())
    starts: list[tuple] = []

    async def spawn(*args, **kw):
        starts.append(args)
        raise AssertionError("the CLI was started outside its sandbox")

    monkeypatch.setattr(agy.asyncio, "create_subprocess_exec", spawn)
    client = GeminiOAuthClient(EventBus())

    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()
    chunks = await _chat(client, tools=_APP_TOOLS)
    await _settle()

    assert chunks[-1].finish_reason == "error"
    assert "requires Linux" in chunks[-1].delta_content
    assert starts == [] and client._warm is None


async def test_warm_prompt_is_written_in_the_same_turn_as_authorization(cli, monkeypatch, ahead):
    waiting = _Waiting(_REPLY)
    _spawn_each(monkeypatch, waiting, _Waiting([]))
    client = GeminiOAuthClient(EventBus())
    client.warm_up("gemini-4-neon-xhigh", _APP_TOOLS)
    await _settle()

    order = []
    check = client._check_still_signed_in
    write = waiting.stdin.write

    def disconnect():
        order.append("logout")
        client.logout()

    def authorize(run):
        check(run)
        order.append("authorized")
        asyncio.get_running_loop().call_soon(disconnect)

    def record(data):
        order.append("write")
        write(data)

    monkeypatch.setattr(client, "_check_still_signed_in", authorize)
    monkeypatch.setattr(waiting.stdin, "write", record)
    await _chat(client, tools=_APP_TOOLS)
    await _settle()
    assert order == ["authorized", "write", "logout"]


# ── Antigravity doesn't answer ──────────────────────────────────────


def _silent(monkeypatch, cli, times: int) -> None:
    """The next ``times`` sign-in checks time out."""
    left = [times]

    def run(args, **kw):
        if args[1:] == ["login", "--status"] and left[0]:
            left[0] -= 1
            raise subprocess.TimeoutExpired(args, kw["timeout"])
        return cli.run(args, **kw)

    monkeypatch.setattr(subprocess, "run", run)


async def test_no_answer_is_not_signed_out(cli, monkeypatch):
    client = GeminiOAuthClient(EventBus())
    account = client.account_key
    _silent(monkeypatch, cli, 2)

    assert await client.refresh() and client.sign_in_unknown
    assert client.account_key == account
    ok, message = await client.test_connection()
    assert not ok and "Couldn't check" in message and "Not signed in" not in message
    assert await client.refresh() and not client.sign_in_unknown

    fresh = GeminiOAuthClient(EventBus(), check=False)
    _silent(monkeypatch, cli, 1)
    assert not await fresh.refresh() and fresh.sign_in_unknown


@pytest.mark.parametrize("silent", [1, 2])
async def test_a_message_is_sent_only_once_the_account_is_known(cli, monkeypatch, silent):
    client = GeminiOAuthClient(EventBus())
    process = _Waiting(_REPLY)
    starts = _spawn_each(monkeypatch, process)
    _silent(monkeypatch, cli, silent)

    chunks = await _chat(client)

    assert client.is_authenticated
    if silent == 1:
        assert _said(chunks) == "Hello."
    else:
        assert not starts and process.stdin.data == b""
        assert "Couldn't check your Google sign-in" in chunks[-1].delta_content
