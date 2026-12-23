"""Subscription chat tests with no real accounts or network access.

Claude Code is replaced by a stand-in process that prints the same
``stream-json`` lines the real CLI does, so the tests cover what the
client makes of them: a reply shown piece by piece, the account's own
model list, and the checks that keep a request off an API key's bill.
"""

import asyncio
import json
import subprocess
from unittest.mock import AsyncMock

import pytest

from polyglot_ai.constants import EVT_AI_MODELS_CHANGED, EVT_AI_STREAM_CHUNK
from polyglot_ai.core.ai import claude_oauth as oauth
from polyglot_ai.core.ai import model_availability, model_catalog
from polyglot_ai.core.ai.claude_oauth import (
    ClaudeOAuthClient,
    _account_models,
    _is_temperature_deprecated_error,
)
from polyglot_ai.core.bridge import EventBus


class TestIsTemperatureDeprecatedError:
    def test_exact_pattern(self):
        assert _is_temperature_deprecated_error(
            "invalid_request_error: `temperature` is deprecated for this model."
        )

    def test_case_insensitive(self):
        assert _is_temperature_deprecated_error("`TEMPERATURE` is DEPRECATED for this model")

    def test_no_match_without_deprecated(self):
        assert not _is_temperature_deprecated_error("`temperature` is unsupported")

    def test_no_match_without_temperature(self):
        assert not _is_temperature_deprecated_error("this parameter is deprecated")

    def test_empty_string(self):
        assert not _is_temperature_deprecated_error("")


@pytest.fixture
def cli(monkeypatch, tmp_path):
    """Claude Code is installed and signed in with a subscription."""
    monkeypatch.setattr(oauth, "_DISABLED", tmp_path / "disabled")
    monkeypatch.setattr(oauth, "_SETTLE_TIMEOUT", 0.05)
    monkeypatch.setattr(oauth.shutil, "which", lambda name: "/bin/claude")
    status = {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, json.dumps(status))
    )
    return status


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
    """Stands in for the CLI: prints ``events`` one line each, then exits."""

    def __init__(self, events, *, returncode=0, stderr=b"", hang=False):
        self.stdin = _Stdin()
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        for event in events:
            line = event if isinstance(event, bytes) else json.dumps(event).encode()
            self.stdout.feed_data(line + b"\n")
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


def _delta(text: str) -> dict:
    return {
        "type": "stream_event",
        "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
    }


_INIT = {"type": "system", "subtype": "init", "apiKeySource": "none"}


def _result(text: str, *, is_error=False, status=None, usage=None) -> dict:
    return {
        "type": "result",
        "result": text,
        "is_error": is_error,
        "api_error_status": status,
        "usage": usage or {"input_tokens": 3, "output_tokens": 5},
    }


def _spawn(monkeypatch, process):
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(oauth.asyncio, "create_subprocess_exec", spawn)
    return spawn


async def _chat(client, **kw):
    messages = kw.pop("messages", [{"role": "user", "content": "private text"}])
    return [c async for c in client.stream_chat(messages, model="claude-sonnet-5-5", **kw)]


# ── Sign-in ─────────────────────────────────────────────────────────


def test_disconnect_is_local_and_persistent(cli):
    ClaudeOAuthClient(EventBus()).logout()
    assert not ClaudeOAuthClient(EventBus()).is_authenticated
    assert ClaudeOAuthClient.run_claude_login()
    assert ClaudeOAuthClient(EventBus()).is_authenticated


async def test_changed_account_cannot_charge_api_key(cli, monkeypatch):
    client = ClaudeOAuthClient(EventBus())
    cli["authMethod"] = "api_key"
    spawn = AsyncMock()
    monkeypatch.setattr(oauth.asyncio, "create_subprocess_exec", spawn)
    chunks = [c async for c in client.stream_chat([{"content": "hi"}])]
    assert "subscription" in chunks[0].delta_content
    spawn.assert_not_called()


async def test_a_cli_that_reports_an_api_key_is_stopped(cli, monkeypatch):
    """The second check: the CLI itself says what it is about to bill."""
    process = _Process(
        [{"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY"}, _delta("hi")],
        hang=True,
    )
    _spawn(monkeypatch, process)

    chunks = await _chat(ClaudeOAuthClient(EventBus()))

    assert "using an API key, not your subscription" in chunks[-1].delta_content
    assert [c.delta_content for c in chunks[:-1]] == []  # nothing of the reply was shown
    assert process.killed


async def test_building_the_client_for_the_ui_does_not_run_the_cli(cli, monkeypatch):
    """Startup and Settings build it on the UI thread; the CLI is asked later."""
    ran = []
    monkeypatch.setattr(oauth, "_status", lambda: ran.append(1) or dict(cli))

    client = ClaudeOAuthClient(EventBus(), check=False)

    assert ran == [] and client.is_authenticated is False
    assert await client.refresh() is True
    assert ran == [1] and client.is_authenticated is True


async def test_sign_in_check_names_the_plan(cli):
    client = ClaudeOAuthClient(EventBus(), check=False)

    assert await client.test_connection() == (True, "Signed in through Claude Code")
    assert client.account_label == "Claude Max"


async def test_sign_in_check_when_signed_out(cli):
    cli["loggedIn"] = False

    ok, message = await ClaudeOAuthClient(EventBus(), check=False).test_connection()

    assert not ok and "Not signed in" in message


# ── Chat ────────────────────────────────────────────────────────────


async def test_the_reply_is_shown_as_it_is_written(cli, monkeypatch):
    process = _Process(
        [_INIT, _delta("Hel"), _delta("lo"), _delta(" there"), _result("Hello there")]
    )
    spawn = _spawn(monkeypatch, process)
    bus = EventBus()
    heard: list[str] = []
    bus.subscribe(EVT_AI_STREAM_CHUNK, lambda content: heard.append(content))

    chunks = await _chat(ClaudeOAuthClient(bus))

    # Three pieces, not one finished answer.
    assert [c.delta_content for c in chunks[:-1]] == ["Hel", "lo", " there"]
    assert heard == ["Hel", "lo", " there"]
    last = chunks[-1]
    assert last.finish_reason == "stop"
    assert last.usage == {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}

    args = spawn.call_args.args
    assert args[args.index("--tools") + 1] == ""
    assert "--safe-mode" in args and "--strict-mcp-config" in args
    assert args[args.index("--model") + 1] == "claude-sonnet-5-5"
    assert args[args.index("--output-format") + 1] == "stream-json"
    assert "--include-partial-messages" in args
    # The conversation goes in on stdin, never on the command line.
    assert "private text" not in str(args)
    assert b"private text" in process.stdin.data and process.stdin.closed


async def test_thinking_and_other_events_are_not_shown_as_the_reply(cli, monkeypatch):
    thinking = {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "delta": {"type": "thinking_delta", "thinking": "let me think"},
        },
    }
    noise = [{"type": "rate_limit_event"}, b"not json at all", {"type": "assistant", "message": {}}]
    process = _Process([_INIT, thinking, *noise, _delta("OK"), _result("OK")])
    _spawn(monkeypatch, process)

    chunks = await _chat(ClaudeOAuthClient(EventBus()))

    assert [c.delta_content for c in chunks[:-1]] == ["OK"]


async def test_a_cli_that_only_gives_the_finished_answer_still_works(cli, monkeypatch):
    _spawn(monkeypatch, _Process([_INIT, _result("All at once")]))

    chunks = await _chat(ClaudeOAuthClient(EventBus()))

    assert [c.delta_content for c in chunks[:-1]] == ["All at once"]


async def test_a_used_up_plan_reads_as_a_usage_limit(cli, monkeypatch):
    limit = "Claude usage limit reached. Your limit will reset at 3pm."
    _spawn(monkeypatch, _Process([_INIT, _result(limit, is_error=True)], returncode=1))

    chunks = await _chat(ClaudeOAuthClient(EventBus()))

    text = chunks[-1].delta_content
    assert "**Claude (Subscription) usage limit reached.**" in text
    assert "reset at 3pm" in text  # when it comes back is worth showing
    assert model_availability.store().hidden("claude_oauth") == []


async def test_a_model_the_plan_lacks_is_hidden_from_the_picker(cli, monkeypatch):
    refusal = (
        "There's an issue with the selected model (claude-sonnet-5-5). "
        "It may not exist or you may not have access to it."
    )
    _spawn(monkeypatch, _Process([_INIT, _result(refusal, is_error=True)], returncode=1))
    bus = EventBus()
    changed: list[str] = []
    bus.subscribe(EVT_AI_MODELS_CHANGED, lambda provider: changed.append(provider))

    client = ClaudeOAuthClient(bus)
    chunks = await _chat(client)

    assert "`claude-sonnet-5-5` isn't available" in chunks[-1].delta_content
    assert client.hidden_models() == ["claude-sonnet-5-5"]
    assert changed == ["claude_oauth"]


async def test_an_error_after_part_of_the_reply_keeps_that_part(cli, monkeypatch):
    process = _Process(
        [
            _INIT,
            _delta("Half an ans"),
            _result("API Error: 529 Overloaded", is_error=True, status=529),
        ],
        returncode=1,
    )
    _spawn(monkeypatch, process)

    chunks = await _chat(ClaudeOAuthClient(EventBus()))

    assert chunks[0].delta_content == "Half an ans"
    assert "is having trouble right now" in chunks[-1].delta_content


async def test_an_outdated_cli_says_to_update(cli, monkeypatch):
    process = _Process([], returncode=1, stderr=b"error: unknown option '--safe-mode'\n")
    _spawn(monkeypatch, process)

    chunks = await _chat(ClaudeOAuthClient(EventBus()))

    assert "too old" in chunks[-1].delta_content and "claude update" in chunks[-1].delta_content


async def test_no_answer_at_all_is_an_error_not_an_empty_reply(cli, monkeypatch):
    _spawn(monkeypatch, _Process([_INIT]))

    chunks = await _chat(ClaudeOAuthClient(EventBus()))

    assert "returned no answer" in chunks[-1].delta_content


async def test_stopping_the_reply_stops_the_cli(cli, monkeypatch):
    process = _Process([_INIT, _delta("first")], hang=True)
    _spawn(monkeypatch, process)

    stream = ClaudeOAuthClient(EventBus()).stream_chat(
        [{"role": "user", "content": "hi"}], model="claude-sonnet-5-5"
    )
    first = await stream.__anext__()
    await stream.aclose()  # what pressing Stop amounts to

    assert first.delta_content == "first"
    assert process.killed


@pytest.mark.parametrize("recovers", [True, False])
async def test_a_silent_cli_retries_once_before_the_first_word(cli, monkeypatch, recovers):
    from polyglot_ai.core.ai import stream_guard

    monkeypatch.setattr(stream_guard, "THINKING_LIMIT", 0.1)
    first = _Process([_INIT], hang=True)
    second = _Process([_INIT, _result("Ready")]) if recovers else _Process([_INIT], hang=True)
    spawn = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr(oauth.asyncio, "create_subprocess_exec", spawn)
    # A short guard alone could mask a competing, longer CLI read timeout.
    waits = []
    original = asyncio.wait_for

    async def record_wait(awaitable, timeout):
        waits.append(timeout)
        return await original(awaitable, timeout)

    monkeypatch.setattr(oauth.asyncio, "wait_for", record_wait)
    chunks = await _chat(ClaudeOAuthClient(EventBus()))

    assert spawn.call_count == 2 and first.killed
    assert waits and all(timeout is None for timeout in waits)
    assert sum("Asking again" in (c.progress or "") for c in chunks) == 1
    if recovers:
        assert chunks[-1].finish_reason == "stop"
        assert "".join(c.delta_content or "" for c in chunks) == "Ready"
    else:
        assert chunks[-1].error_kind == "timeout"
        assert second.killed


async def test_images_are_refused_before_the_cli_is_started(cli, monkeypatch):
    spawn = _spawn(monkeypatch, _Process([]))
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            ],
        }
    ]

    chunks = await _chat(ClaudeOAuthClient(EventBus()), messages=messages)

    assert "Anthropic API key" in chunks[-1].delta_content
    spawn.assert_not_called()


# ── The account's models ────────────────────────────────────────────

_CLI_MODELS = [
    {
        "value": "default",
        "resolvedModel": "claude-opus-5-5",
        "displayName": "Default (recommended)",
        "description": "Opus 5.5 · For complex work and everyday tasks",
    },
    {
        "value": "opus",
        "resolvedModel": "claude-opus-5-5",
        "displayName": "Opus 5.5",
        "description": "For complex work and everyday tasks",
    },
    {
        "value": "haiku",
        "resolvedModel": "claude-haiku-5-5",
        "displayName": "Haiku 5.5",
        "description": "Fastest for quick answers",
    },
    {
        "value": "claude-opus-4-8",
        "resolvedModel": "claude-opus-4-8",
        "displayName": "Opus 4.8",
        "description": "For complex work and everyday tasks",
        "overflow": True,
    },
]


_NEW_MODEL = {
    "value": "opus",
    "resolvedModel": "claude-opus-9",
    "displayName": "Opus 9",
    "description": "For complex work",
}


def _handshake(models=_CLI_MODELS, plan="Claude Max") -> dict:
    return {
        "type": "control_response",
        "response": {
            "subtype": "success",
            "response": {"models": models, "account": {"subscriptionType": plan}},
        },
    }


def test_aliases_collapse_to_one_entry_per_model_in_the_clis_order():
    assert _account_models({"models": _CLI_MODELS}) == [
        ("claude-opus-5-5", "Claude Opus 5.5", "For complex work and everyday tasks", True),
        ("claude-haiku-5-5", "Claude Haiku 5.5", "Fastest for quick answers", True),
        ("claude-opus-4-8", "Claude Opus 4.8", "For complex work and everyday tasks", False),
    ]


def test_a_default_entry_alone_still_names_its_model():
    assert _account_models({"models": _CLI_MODELS[:1]}) == [
        ("claude-opus-5-5", "Claude Opus 5.5", "For complex work and everyday tasks", True)
    ]


@pytest.mark.parametrize("answer", [{}, {"models": None}, {"models": [{"value": "opus"}, "junk"]}])
def test_an_answer_without_usable_models_gives_none(answer):
    assert _account_models(answer) == []


async def test_the_model_list_is_the_accounts_own(cli, monkeypatch):
    listed = _handshake([*_CLI_MODELS, _NEW_MODEL])
    process = _Process([{"type": "system", "subtype": "init"}, listed], hang=True)
    spawn = _spawn(monkeypatch, process)
    client = ClaudeOAuthClient(EventBus())

    models = await client.list_models()

    assert models == ["claude-opus-5-5", "claude-haiku-5-5", "claude-opus-4-8", "claude-opus-9"]
    assert client.models_verified
    assert client.account_label == "Claude Max"
    # Current models are put forward; older ones are kept but folded away.
    assert client.is_featured("claude-opus-5-5") is True
    assert client.is_featured("claude-opus-4-8") is False
    # A model the built-in table has never heard of gets a proper name.
    assert model_catalog.display_name("claude_oauth:claude-opus-9") == "Claude Opus 9"
    assert model_catalog.description("claude-opus-9") == "For complex work"

    # Only the handshake was sent: no prompt, so nothing is used from the plan.
    sent = json.loads(process.stdin.data)
    assert sent["type"] == "control_request" and sent["request"] == {"subtype": "initialize"}
    args = spawn.call_args.args
    assert args[args.index("--input-format") + 1] == "stream-json"
    assert "--model" not in args
    assert process.killed  # not left running once the answer is in


async def test_a_model_released_since_the_clis_saved_list_is_found(cli, monkeypatch):
    """The first answer comes from disk; the CLI updates that before it exits."""
    first = _Process([_handshake()])
    second = _Process([_handshake([_NEW_MODEL, *_CLI_MODELS])], hang=True)
    spawn = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr(oauth.asyncio, "create_subprocess_exec", spawn)

    models = await ClaudeOAuthClient(EventBus()).list_models()

    assert "claude-opus-9" in models
    assert not first.killed  # stopping it here is what kept the old list
    assert second.killed


async def test_a_cli_that_never_exits_is_stopped_and_its_answer_used(cli, monkeypatch):
    process = _Process([_handshake()], hang=True)
    spawn = _spawn(monkeypatch, process)

    models = await ClaudeOAuthClient(EventBus()).list_models()

    assert models[0] == "claude-opus-5-5"
    assert process.killed
    assert spawn.await_count == 1


@pytest.mark.parametrize("second", [OSError("gone"), _Process])
async def test_the_first_answer_stands_when_the_second_fails(cli, monkeypatch, second):
    again = second if isinstance(second, OSError) else second([], returncode=1)
    spawn = AsyncMock(side_effect=[_Process([_handshake()]), again])
    monkeypatch.setattr(oauth.asyncio, "create_subprocess_exec", spawn)
    client = ClaudeOAuthClient(EventBus())

    assert (await client.list_models())[0] == "claude-opus-5-5"
    assert client.models_verified


async def test_an_old_cli_falls_back_to_the_built_in_list(cli, monkeypatch):
    _spawn(monkeypatch, _Process([], returncode=1, stderr=b"error: unknown option"))
    client = ClaudeOAuthClient(EventBus())

    models = await client.list_models()

    assert models == oauth.DEFAULT_MODELS
    assert not client.models_verified
    assert client.is_featured(models[0]) is None  # no opinion: the catalogue decides


async def test_no_models_are_listed_while_signed_out(cli, monkeypatch):
    cli["loggedIn"] = False
    spawn = _spawn(monkeypatch, _Process([]))

    assert await ClaudeOAuthClient(EventBus()).list_models() == []
    spawn.assert_not_called()


async def test_the_chat_check_uses_the_lightest_current_model(cli, monkeypatch):
    client = ClaudeOAuthClient(EventBus())
    _spawn(monkeypatch, _Process([_handshake()], hang=True))
    await client.list_models()
    spawn = _spawn(monkeypatch, _Process([_INIT, _delta("OK"), _result("OK")]))

    health = await client.check_health()

    assert health.ok and health.model == "claude-haiku-5-5"
    assert health.account == "Claude Max"
    args = spawn.call_args.args
    assert args[args.index("--model") + 1] == "claude-haiku-5-5"


async def test_signed_in_but_out_of_allowance_is_reported_as_such(cli, monkeypatch):
    client = ClaudeOAuthClient(EventBus())
    limit = _result("You've hit your limit · resets 3pm", is_error=True)
    _spawn(monkeypatch, _Process([_INIT, limit], returncode=1))

    health = await client.check_health(model="claude-haiku-5-5")

    assert (health.signed_in, health.chat_ok) == (True, False)
    assert health.badge == "Limit reached"


# ── Which account ────────────────────────────────────────────────────


async def test_another_plan_does_not_inherit_what_the_last_one_was_refused(cli, monkeypatch):
    """Pro to Max: a model the old plan lacked must not stay hidden for a week."""
    cli["subscriptionType"] = "pro"
    cli["email"] = "someone@example.com"
    client = ClaudeOAuthClient(EventBus())
    model_availability.store().mark_unavailable(
        "claude_oauth", "claude-opus-5-5", account=client.account_key
    )
    assert client.visible_models(["claude-opus-5-5", "claude-haiku-5-5"]) == ["claude-haiku-5-5"]

    cli["subscriptionType"] = "max"
    await client.refresh()

    assert client.visible_models(["claude-opus-5-5", "claude-haiku-5-5"]) == [
        "claude-opus-5-5",
        "claude-haiku-5-5",
    ]
    assert client.hidden_models() == []


async def test_another_account_gets_its_own_model_list(cli, monkeypatch):
    cli["email"] = "first@example.com"
    spawn = _spawn(monkeypatch, _Process([_handshake()], hang=True))
    client = ClaudeOAuthClient(EventBus())
    await client.list_models()
    await client.list_models()
    assert spawn.await_count == 1  # cached

    cli["email"] = "second@example.com"
    await client.refresh()
    spawn.return_value = _Process([_handshake()], hang=True)
    await client.list_models()

    assert spawn.await_count == 2


async def test_the_same_account_keeps_its_cached_list(cli, monkeypatch):
    spawn = _spawn(monkeypatch, _Process([_handshake()], hang=True))
    client = ClaudeOAuthClient(EventBus())
    await client.list_models()

    await client.refresh()  # as before every chat request
    await client.list_models()

    assert spawn.await_count == 1


def test_the_account_is_kept_as_a_fingerprint_not_an_address(cli):
    cli["email"] = "someone@example.com"

    client = ClaudeOAuthClient(EventBus())

    assert client.account_key and "someone" not in client.account_key


def test_disconnecting_does_not_run_the_cli(cli, monkeypatch):
    """``check=False`` plus ``logout`` is all Settings does: no subprocess, no wait."""

    def fail(*a, **kw):
        raise AssertionError("the claude CLI was run")

    monkeypatch.setattr(subprocess, "run", fail)

    client = ClaudeOAuthClient(EventBus(), check=False)

    assert client.logout() == "Disconnected from Polyglot AI"
    assert oauth._DISABLED.exists()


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


def _event(inner: dict) -> dict:
    return {"type": "stream_event", "event": inner}


def _asks_for(index: int, call_id: str, name: str, *pieces: str) -> list[dict]:
    """What the CLI prints while the model writes one tool request."""
    block = {"type": "tool_use", "id": call_id, "name": name, "input": {}}
    return [
        _event({"type": "content_block_start", "index": index, "content_block": block}),
        *(
            _event(
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "input_json_delta", "partial_json": piece},
                }
            )
            for piece in pieces
        ),
        _event({"type": "content_block_stop", "index": index}),
    ]


def _message_ends(reason: str, **usage) -> dict:
    return _event({"type": "message_delta", "delta": {"stop_reason": reason}, "usage": usage})


_MESSAGE_STARTS = _event({"type": "message_start", "message": {"usage": {}}})


def _spawn_with_tools(monkeypatch, process):
    """Like ``_spawn``, and keeps what the CLI was handed in files."""
    seen: dict = {}

    async def spawn(*args, cwd=None, env=None, **kw):
        seen.update(args=args, env=env, cwd=cwd)
        for flag, key in (("--mcp-config", "servers"), ("--system-prompt-file", "system")):
            if flag in args:
                with open(args[args.index(flag) + 1], encoding="utf-8") as handle:
                    seen[key] = handle.read()
        if "servers" in seen:
            server = json.loads(seen["servers"])["mcpServers"]["app"]
            seen["server"] = server
            with open(server["args"][-1], encoding="utf-8") as handle:
                seen["tools"] = json.load(handle)
        return process

    monkeypatch.setattr(oauth.asyncio, "create_subprocess_exec", spawn)
    return seen


def _calls(chunks) -> list[tuple[str, str, str]]:
    from polyglot_ai.core.ai.tool_streaming import ToolCallAccumulator

    together = ToolCallAccumulator()
    for chunk in chunks:
        together.add_chunk(chunk.tool_calls)
    return [(call.id, call.function_name, call.arguments) for call in together.build()]


async def test_a_tool_the_model_asks_for_goes_to_the_chat_and_the_cli_is_stopped(cli, monkeypatch):
    # The real CLI would now run the tool and carry on: it never gets to.
    process = _Process(
        [
            _INIT,
            _MESSAGE_STARTS,
            *_asks_for(0, "toolu_1", "mcp__app__file_read", '{"path": "REA', 'DME.md"}'),
            _message_ends(
                "tool_use",
                input_tokens=2,
                cache_creation_input_tokens=300,
                cache_read_input_tokens=9000,
                output_tokens=40,
            ),
        ],
        hang=True,
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(
        ClaudeOAuthClient(EventBus()), tools=_APP_TOOLS, system_prompt="private project notes"
    )

    assert _calls(chunks) == [("toolu_1", "file_read", '{"path": "README.md"}')]
    last = chunks[-1]
    assert last.finish_reason == "tool_calls"
    # Everything the model read counts, including what it already held.
    assert last.usage == {
        "prompt_tokens": 9302,
        "completion_tokens": 40,
        "total_tokens": 9342,
        "cached_tokens": 9000,
    }
    assert process.killed


async def test_the_cli_is_shown_the_apps_tools_and_keeps_its_own_switched_off(cli, monkeypatch):
    process = _Process([_INIT, _delta("Done."), _result("Done.")])
    seen = _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(
        ClaudeOAuthClient(EventBus()), tools=_APP_TOOLS, system_prompt="private project notes"
    )

    assert [c.delta_content for c in chunks[:-1]] == ["Done."]
    assert chunks[-1].finish_reason == "stop"

    args = seen["args"]
    # None of the CLI's own tools, settings, skills or other servers.
    assert args[args.index("--tools") + 1] == ""
    assert args[args.index("--setting-sources") + 1] == ""
    assert "--disable-slash-commands" in args and "--strict-mcp-config" in args
    assert "--no-session-persistence" in args
    assert args[args.index("--allowedTools") + 1] == "mcp__app"
    assert seen["env"]["ENABLE_TOOL_SEARCH"] == "false"
    # Safe mode would switch the tool list off too.
    assert "--safe-mode" not in args

    assert seen["tools"] == [
        {
            "name": "file_read",
            "description": "Read a file from the project.",
            "inputSchema": _APP_TOOLS[0]["function"]["parameters"],
        },
        {
            "name": "git_status",
            "description": "Show git status.",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]
    # Listed by the bridge script, run apart from the app and the user's Python setup.
    assert seen["server"]["args"][:2] == ["-I", "-S"]
    assert seen["server"]["args"][2].endswith("claude_tool_bridge.py")

    # The system prompt is the CLI's system prompt, and neither it, the
    # tools nor the chat is on the command line.
    assert seen["system"] == "private project notes"
    assert "private" not in str(args) and "file_read" not in str(args)
    sent = json.loads(process.stdin.data)
    blocks = [block["text"] for block in sent["message"]["content"]]
    assert json.loads(blocks[-1]) == {"role": "user", "content": "private text"}
    assert "private project notes" not in process.stdin.data.decode()
    assert process.stdin.closed


async def test_text_and_several_tools_in_one_reply(cli, monkeypatch):
    text = _event(
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Looking."},
        }
    )
    process = _Process(
        [
            _INIT,
            _MESSAGE_STARTS,
            text,
            *_asks_for(1, "toolu_1", "mcp__app__git_status"),
            *_asks_for(2, "toolu_2", "mcp__app__file_read", '{"path": "a.py"}'),
            _message_ends("tool_use", output_tokens=9),
        ],
        hang=True,
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(ClaudeOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert "".join(c.delta_content or "" for c in chunks) == "Looking."
    assert _calls(chunks) == [
        ("toolu_1", "git_status", ""),
        ("toolu_2", "file_read", '{"path": "a.py"}'),
    ]
    assert chunks[-1].finish_reason == "tool_calls"


async def test_a_tool_the_app_never_offered_is_left_to_the_cli_to_refuse(cli, monkeypatch):
    # The CLI answers such a request itself and the model carries on.
    process = _Process(
        [
            _INIT,
            _MESSAGE_STARTS,
            *_asks_for(0, "toolu_1", "Bash", '{"command": "ls"}'),
            _message_ends("tool_use"),
            _MESSAGE_STARTS,
            _delta("I can't run that here."),
            _message_ends("end_turn"),
            _result("I can't run that here."),
        ]
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(ClaudeOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert _calls(chunks) == []
    assert chunks[-1].finish_reason == "stop"
    assert "".join(c.delta_content or "" for c in chunks) == "I can't run that here."
    assert not process.killed


async def test_earlier_tool_calls_and_results_are_part_of_the_conversation(cli, monkeypatch):
    process = _Process([_INIT, _delta("It says Demo."), _result("It says Demo.")])
    _spawn_with_tools(monkeypatch, process)
    messages = [
        {"role": "user", "content": "first line of the readme?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "toolu_1",
                    "type": "function",
                    "function": {"name": "file_read", "arguments": '{"path": "README.md"}'},
                },
                {
                    "id": "toolu_2",
                    "type": "function",
                    "function": {"name": "git_status", "arguments": ""},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_1", "content": "# Demo"},
        {"role": "tool", "tool_call_id": "toolu_2", "content": "clean"},
    ]

    await _chat(ClaudeOAuthClient(EventBus()), tools=_APP_TOOLS, messages=messages)

    sent = json.loads(process.stdin.data)
    turns = [json.loads(block["text"]) for block in sent["message"]["content"][1:]]
    assert turns == [
        {"role": "user", "content": "first line of the readme?"},
        {
            "role": "assistant",
            "content": "",
            # Under the names the model would use to call them again.
            "tool_calls": [
                {
                    "id": "toolu_1",
                    "name": "mcp__app__file_read",
                    "arguments": {"path": "README.md"},
                },
                {"id": "toolu_2", "name": "mcp__app__git_status", "arguments": {}},
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_1", "content": "# Demo"},
        {"role": "tool", "tool_call_id": "toolu_2", "content": "clean"},
    ]


async def test_a_longer_conversation_repeats_the_shorter_one_block_for_block(cli, monkeypatch):
    """What lets the next step of a task reuse what the model has already read."""
    sent = []
    for messages in (
        [{"role": "user", "content": "one"}],
        [
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "two"},
            {"role": "user", "content": "three"},
        ],
    ):
        process = _Process([_INIT, _delta("ok"), _result("ok")])
        _spawn_with_tools(monkeypatch, process)
        await _chat(ClaudeOAuthClient(EventBus()), tools=_APP_TOOLS, messages=messages)
        sent.append(json.loads(process.stdin.data)["message"]["content"])

    shorter, longer = sent
    assert len(longer) == len(shorter) + 2
    assert longer[: len(shorter)] == shorter


def test_a_tool_name_the_cli_would_not_take_gets_a_stand_in():
    tools = [
        {"type": "function", "function": {"name": "file_read"}},
        {"type": "function", "function": {"name": "server.with/odd name"}},
        {"type": "function", "function": {"name": "x" * 70}},
        {"type": "function", "function": {}},
    ]

    listed, names = oauth._exposed_tools(tools)

    assert [tool["name"] for tool in listed] == ["file_read", "tool_1", "tool_2"]
    assert names == {
        "mcp__app__file_read": "file_read",
        "mcp__app__tool_1": "server.with/odd name",
        "mcp__app__tool_2": "x" * 70,
    }
    # Every name fits what the API allows once the CLI has prefixed it.
    assert all(len(name) <= 64 for name in names)


async def test_a_stand_in_name_comes_back_as_the_apps_own(cli, monkeypatch):
    tools = [{"type": "function", "function": {"name": "odd.name", "description": "Odd."}}]
    process = _Process(
        [
            _INIT,
            _MESSAGE_STARTS,
            *_asks_for(0, "toolu_1", "mcp__app__tool_0", "{}"),
            _message_ends("tool_use"),
        ],
        hang=True,
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(ClaudeOAuthClient(EventBus()), tools=tools)

    assert _calls(chunks) == [("toolu_1", "odd.name", "{}")]


async def test_without_tools_the_cli_stays_in_safe_mode(cli, monkeypatch):
    process = _Process([_INIT, _delta("Hi"), _result("Hi")])
    seen = _spawn_with_tools(monkeypatch, process)

    await _chat(ClaudeOAuthClient(EventBus()), tools=[])

    assert "--safe-mode" in seen["args"] and "--mcp-config" not in seen["args"]
    assert seen["env"] is None


async def test_a_reply_that_fails_after_asking_for_a_tool_passes_no_tool_on(cli, monkeypatch):
    """The request was streamed, then the CLI reported an error instead of finishing it."""
    from polyglot_ai.core.ai.models import FINISH_ERROR

    process = _Process(
        [
            _INIT,
            _MESSAGE_STARTS,
            *_asks_for(0, "toolu_1", "mcp__app__file_read", '{"path": "README.md"}'),
            _result("Usage limit reached", is_error=True, status=429),
        ]
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(ClaudeOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert not any(chunk.tool_calls for chunk in chunks)
    assert _calls(chunks) == []
    assert chunks[-1].finish_reason == FINISH_ERROR


async def test_a_tool_request_cut_short_is_not_passed_on(cli, monkeypatch):
    """Out of output tokens half-way through the arguments: not a request to run."""
    process = _Process(
        [
            _INIT,
            _MESSAGE_STARTS,
            *_asks_for(0, "toolu_1", "mcp__app__file_read", '{"path": "REA'),
            _message_ends("max_tokens"),
            _result("", is_error=True),
        ]
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(ClaudeOAuthClient(EventBus()), tools=_APP_TOOLS)

    assert not any(chunk.tool_calls for chunk in chunks)


async def test_a_tool_request_reaches_the_chat_in_one_piece(cli, monkeypatch):
    process = _Process(
        [
            _INIT,
            _MESSAGE_STARTS,
            *_asks_for(0, "toolu_1", "mcp__app__file_read", '{"pa', 'th": "a', '.py"}'),
            _message_ends("tool_use"),
        ],
        hang=True,
    )
    _spawn_with_tools(monkeypatch, process)

    chunks = await _chat(ClaudeOAuthClient(EventBus()), tools=_APP_TOOLS)

    # Whole, and only once the model had finished asking.
    assert [chunk.tool_calls for chunk in chunks if chunk.tool_calls] == [
        [
            {
                "index": 0,
                "id": "toolu_1",
                "function": {"name": "file_read", "arguments": '{"path": "a.py"}'},
            }
        ]
    ]


def test_a_stand_in_name_never_lands_on_a_tool_that_has_it():
    tools = [
        {"type": "function", "function": {"name": "odd.one"}},
        {"type": "function", "function": {"name": "tool_0"}},
        {"type": "function", "function": {"name": "odd/two"}},
        {"type": "function", "function": {"name": "tool_3"}},
        {"type": "function", "function": {"name": "tool_2"}},
    ]

    for prefix in ("mcp__app__", ""):
        listed, names = oauth._exposed_tools(tools, prefix=prefix)

        shown = [tool["name"] for tool in listed]
        assert len(set(shown)) == len(tools)
        # Every tool can still be reached, each under a name of its own.
        assert sorted(names.values()) == sorted(t["function"]["name"] for t in tools)
        assert names[prefix + "tool_0"] == "tool_0"
        assert names[prefix + "tool_2"] == "tool_2" and names[prefix + "tool_3"] == "tool_3"


def test_the_same_tool_offered_twice_is_listed_once():
    tools = [
        {"type": "function", "function": {"name": "file_read", "description": "first"}},
        {"type": "function", "function": {"name": "file_read", "description": "second"}},
    ]

    listed, names = oauth._exposed_tools(tools)

    assert [(tool["name"], tool["description"]) for tool in listed] == [("file_read", "first")]
    assert names == {"mcp__app__file_read": "file_read"}


# ── How a text reply ends ────────────────────────────────────────────


def _finishes(chunks) -> list[str]:
    return [c.finish_reason for c in chunks if c.finish_reason]


async def test_a_text_reply_the_cli_finished_ends_with_stop(cli, monkeypatch):
    events = [_INIT, _delta("Hello"), _message_ends("end_turn"), _result("Hello")]
    _spawn(monkeypatch, _Process(events))

    assert _finishes(await _chat(ClaudeOAuthClient(EventBus()))) == ["stop"]


@pytest.mark.parametrize(
    ("reason", "finish"),
    [
        ("max_tokens", "length"),
        ("model_context_window_exceeded", "length"),
        ("refusal", "content_filter"),
    ],
)
async def test_a_text_reply_the_model_cut_short_says_so(cli, monkeypatch, reason, finish):
    events = [_INIT, _delta("Half a"), _message_ends(reason), _result("Half a")]
    _spawn(monkeypatch, _Process(events))

    assert _finishes(await _chat(ClaudeOAuthClient(EventBus()))) == [finish]


async def test_text_from_a_cli_that_left_without_a_result_is_not_a_reply(cli, monkeypatch):
    """It wrote something and exited, code 0, without ever reporting a result."""
    from polyglot_ai.core.ai.models import FINISH_ERROR

    _spawn(monkeypatch, _Process([_INIT, _delta("Half a")]))

    chunks = await _chat(ClaudeOAuthClient(EventBus()))

    assert _finishes(chunks) == [FINISH_ERROR]


@pytest.mark.parametrize("during_first", [True, False])
async def test_account_change_discards_inflight_model_metadata(cli, monkeypatch, during_first):
    cli["email"] = "first@example.com"
    client = ClaudeOAuthClient(EventBus())
    waiting, resume = asyncio.Event(), asyncio.Event()
    old = _handshake([_NEW_MODEL], "Old plan")["response"]["response"]
    new = _handshake(plan="New plan")["response"]["response"]
    learned = []
    monkeypatch.setattr(model_catalog, "learn", lambda model, **kw: learned.append(model))

    async def discover(path, *, settle):
        if cli["email"] == "second@example.com":
            return new, False
        if settle == during_first:
            waiting.set()
            await resume.wait()
        return old, settle

    lookup = AsyncMock(side_effect=discover)
    monkeypatch.setattr(client, "_ask_for_models", lookup)
    pending = asyncio.create_task(client.list_models())
    await asyncio.wait_for(waiting.wait(), 1)
    cli["email"] = "second@example.com"
    await client.refresh()
    current = await client.list_models()
    resume.set()
    assert await pending == current
    assert lookup.await_count == (2 if during_first else 3)
    assert client.account_label == "New plan"
    assert client.is_featured("claude-opus-5-5") is True
    assert "claude-opus-9" not in learned
    assert client.models_verified


async def test_silent_recheck_is_bounded_and_first_answer_stays_verified(cli, monkeypatch):
    monkeypatch.setattr(oauth, "_RECHECK_TIMEOUT", 0.05)
    stalled = _Process([], hang=True)
    spawn = AsyncMock(side_effect=[_Process([_handshake()]), stalled])
    monkeypatch.setattr(oauth.asyncio, "create_subprocess_exec", spawn)
    client = ClaudeOAuthClient(EventBus())
    models = await asyncio.wait_for(client.list_models(), 1)
    assert stalled.killed
    assert models[0] == "claude-opus-5-5"
    assert client.models_verified and client.account_label == "Claude Max"


async def test_cancel_during_recheck_stops_cli_without_publishing(cli, monkeypatch):
    stalled = _Process([], hang=True)
    started = asyncio.Event()

    async def spawn(*args, **kwargs):
        if not first.killed and first.returncode is None:
            return first
        started.set()
        return stalled

    first = _Process([_handshake()])
    monkeypatch.setattr(oauth.asyncio, "create_subprocess_exec", spawn)
    client = ClaudeOAuthClient(EventBus())
    task = asyncio.create_task(client.list_models())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stalled.killed
    assert not client.models_verified


async def test_logout_during_status_check_cannot_restore_old_account(cli, monkeypatch):
    client = ClaudeOAuthClient(EventBus())
    pending = asyncio.get_running_loop().create_future()
    started = asyncio.Event()

    async def delayed_status(fn):
        started.set()
        return await pending

    monkeypatch.setattr(oauth.asyncio, "to_thread", delayed_status)
    task = asyncio.create_task(client.refresh())
    await started.wait()
    client.logout()
    pending.set_result(cli)
    assert await task is False
    assert client.account_label == ""


# ── A reply that breaks off while the model asks for tools ───────────
# (the rest of it, for every provider, is in ``test_stream_guard``)

_HALF = _asks_for(0, "half", "mcp__app__file_read", '{"path": "REA')[:2]
_STOPS = _event({"type": "message_stop"})


async def _broken(monkeypatch, *events, **how):
    """The reply to ``events``, and how often the CLI was started."""
    started = []

    async def spawn(*args, **kwargs):
        started.append(_Process([_INIT, _MESSAGE_STARTS, *events], **how))
        return started[-1]

    monkeypatch.setattr(oauth.asyncio, "create_subprocess_exec", spawn)
    chunks = await _chat(ClaudeOAuthClient(EventBus()), tools=_APP_TOOLS)
    return chunks, len(started)


@pytest.mark.parametrize(
    ("after", "how"),
    [
        ([], {"returncode": 1, "stderr": b"socket hang up"}),
        ([], {}),
        ([_result("All done!")], {}),
        ([_STOPS], {"hang": True}),
        # The CLI told the model its request failed, and it carried on.
        ([_MESSAGE_STARTS, _delta("All done!"), _message_ends("end_turn"), _result("x")], {}),
    ],
    ids=["exit 1", "exit 0", "a successful result", "message over", "another message"],
)
async def test_a_half_written_request_is_never_an_answer(cli, monkeypatch, after, how):
    chunks, started = await _broken(monkeypatch, *_HALF, *after, **how)

    assert started == 2
    assert chunks[-1].finish_reason == "error"
    assert "All done!" not in "".join(c.delta_content or "" for c in chunks)
    assert _calls(chunks) == []


async def test_a_used_up_plan_during_a_request_is_not_asked_again(cli, monkeypatch):
    limit = _result("You've hit your usage limit", is_error=True, status=429)
    chunks, started = await _broken(monkeypatch, *_HALF, limit)
    assert started == 1 and chunks[-1].error_kind == "usage_limit"


async def test_a_request_too_long_for_the_reply_is_not_asked_again(cli, monkeypatch):
    chunks, started = await _broken(monkeypatch, *_HALF, _message_ends("max_tokens"), hang=True)
    assert started == 1 and "smaller steps" in chunks[-1].delta_content


# ── Claude Code doesn't answer ──────────────────────────────────────


def _answers(monkeypatch, status, *first) -> None:
    """``first`` one per check (raised, or printed), then ``status`` for good."""
    waiting = list(first)

    def run(args, **kw):
        said = waiting.pop(0) if waiting else json.dumps(status)
        if isinstance(said, Exception):
            raise said
        return subprocess.CompletedProcess(args, 0, said)

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize(
    "said", [subprocess.TimeoutExpired("claude", 10), OSError("busy"), "", "[]", "{}"]
)
async def test_no_answer_is_not_signed_out(cli, monkeypatch, said):
    client = ClaudeOAuthClient(EventBus())
    _answers(monkeypatch, cli, said, said)

    assert await client.refresh() and client.sign_in_unknown
    assert client.account_label == "Claude Max"
    ok, message = await client.test_connection()
    assert not ok and "Couldn't check" in message
    cli["loggedIn"] = False
    assert not await client.refresh() and not client.sign_in_unknown


@pytest.mark.parametrize("silent", [1, 2])
async def test_a_message_is_sent_only_once_the_sign_in_is_known(cli, monkeypatch, silent):
    client = ClaudeOAuthClient(EventBus())
    spawn = _spawn(monkeypatch, _Process([_INIT, _delta("Hello."), _result("Hello.")]))
    _answers(monkeypatch, cli, *[subprocess.TimeoutExpired("claude", 10)] * silent)

    messages = [{"role": "user", "content": "private text"}]
    chunks = [c async for c in client.stream_chat(messages, model="claude-opus-4-8")]
    said = "".join(c.delta_content or "" for c in chunks)

    assert client.is_authenticated
    if silent == 1:
        assert said == "Hello."
    else:
        spawn.assert_not_called()
        assert "Couldn't check your Claude sign-in" in said
