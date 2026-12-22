"""Tests for the OpenAI OAuth provider (OpenAIOAuthClient).

F14: Neither OAuth provider had test coverage. These tests cover credential
file parsing and the is_authenticated property using mocked filesystem access —
no live credentials or network calls are made.
"""

from __future__ import annotations

import json

import httpx
import pytest

from polyglot_ai.constants import EVT_AI_ERROR, EVT_AI_MODELS_CHANGED
from polyglot_ai.core.ai import model_availability, model_catalog
from polyglot_ai.core.ai import openai_oauth as codex
from polyglot_ai.core.ai.openai_oauth import OpenAIOAuthClient
from polyglot_ai.core.bridge import EventBus


class TestOpenAIOAuthClientCredentialLoading:
    def test_no_auth_file_is_not_authenticated(self, tmp_path, monkeypatch):
        """With no auth file the client must not claim to be authenticated."""
        monkeypatch.setattr(
            "polyglot_ai.core.ai.openai_oauth.CODEX_AUTH_FILE",
            tmp_path / "nonexistent.json",
        )
        client = OpenAIOAuthClient(EventBus())
        assert not client.is_authenticated

    def test_valid_auth_file_loads_token(self, tmp_path, monkeypatch):
        """A well-formed auth.json must populate the access token."""
        auth_file = tmp_path / "auth.json"
        payload = {
            "tokens": {
                "access_token": "test-access-token",
                "refresh_token": "test-refresh-token",
            }
        }
        auth_file.write_text(json.dumps(payload), encoding="utf-8")
        auth_file.chmod(0o600)

        monkeypatch.setattr(
            "polyglot_ai.core.ai.openai_oauth.CODEX_AUTH_FILE",
            auth_file,
        )
        client = OpenAIOAuthClient(EventBus())
        assert client.is_authenticated

    def test_missing_tokens_key_is_not_authenticated(self, tmp_path, monkeypatch):
        """An auth file without a 'tokens' key leaves the client unauthenticated."""
        auth_file = tmp_path / "auth.json"
        auth_file.write_text(json.dumps({"other": "data"}), encoding="utf-8")
        auth_file.chmod(0o600)

        monkeypatch.setattr(
            "polyglot_ai.core.ai.openai_oauth.CODEX_AUTH_FILE",
            auth_file,
        )
        client = OpenAIOAuthClient(EventBus())
        assert not client.is_authenticated

    def test_malformed_json_does_not_raise(self, tmp_path, monkeypatch):
        """A JSON parse error must be swallowed; the client stays unauthenticated."""
        auth_file = tmp_path / "auth.json"
        auth_file.write_text("{invalid json", encoding="utf-8")
        auth_file.chmod(0o600)

        monkeypatch.setattr(
            "polyglot_ai.core.ai.openai_oauth.CODEX_AUTH_FILE",
            auth_file,
        )
        client = OpenAIOAuthClient(EventBus())
        assert not client.is_authenticated

    def test_symlink_auth_file_rejected(self, tmp_path, monkeypatch):
        """A symlink auth file must be rejected for security."""
        real_file = tmp_path / "real.json"
        real_file.write_text(json.dumps({"tokens": {"access_token": "tok"}}), encoding="utf-8")
        link = tmp_path / "auth.json"
        link.symlink_to(real_file)

        monkeypatch.setattr(
            "polyglot_ai.core.ai.openai_oauth.CODEX_AUTH_FILE",
            link,
        )
        client = OpenAIOAuthClient(EventBus())
        assert not client.is_authenticated

    def test_display_name(self, tmp_path, monkeypatch):
        """Provider display name must be stable — callers use it in the UI model selector."""
        monkeypatch.setattr(
            "polyglot_ai.core.ai.openai_oauth.CODEX_AUTH_FILE",
            tmp_path / "nonexistent.json",
        )
        client = OpenAIOAuthClient(EventBus())
        assert client.display_name == "OpenAI (Subscription)"
        assert client.name == "openai_oauth"


# ── The account's models, failures, and the chat check ──────────────
#
# The backend is replaced by ``httpx.MockTransport``: no network, no
# real account.

_BACKEND_MODELS = {
    "models": [
        {
            "slug": "gpt-old",
            "display_name": "GPT-Old",
            "description": "Legacy model.",
            "visibility": "hide",
            "priority": 9,
            "input_modalities": ["text"],
        },
        {
            "slug": "gpt-6.2-sol",
            "display_name": "GPT-6.2-Sol",
            "description": "Fast, go-to model.",
            "visibility": "list",
            "priority": 3,
            "input_modalities": ["text", "image"],
        },
        {
            "slug": "gpt-6.3-astra",
            "display_name": "GPT-6.3-Astra",
            "description": "Our most capable model.",
            "visibility": "list",
            "priority": 1,
            "input_modalities": ["text", "image"],
        },
        {
            "slug": "gpt-text",
            "display_name": "GPT-Text",
            "description": "Text only.",
            "visibility": "list",
            "priority": 5,
            "input_modalities": ["text"],
        },
    ]
}


@pytest.fixture
def backend(monkeypatch, tmp_path):
    """A signed-in client talking to a scripted backend.

    ``backend.handler`` is called with each request and returns the
    response; ``backend.requests`` records what was asked.
    """
    monkeypatch.setattr(codex, "CODEX_AUTH_FILE", tmp_path / "auth.json")

    class _Backend:
        requests: list[httpx.Request] = []
        handler = staticmethod(lambda request: httpx.Response(200, json=_BACKEND_MODELS))

    state = _Backend()
    state.requests = []
    real_client = httpx.AsyncClient

    def handle(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        return state.handler(request)

    monkeypatch.setattr(
        codex.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw),
    )

    async def no_wait(_seconds):
        pass

    monkeypatch.setattr(codex.asyncio, "sleep", no_wait)
    client = OpenAIOAuthClient(EventBus())
    client._access_token = "tok"
    state.client = client
    return state


async def test_the_model_list_is_the_accounts_own_best_first(backend):
    client = backend.client

    models = await client.list_models()

    # What the backend offers this account, in its order; retired ones left out.
    assert models == ["gpt-6.3-astra", "gpt-6.2-sol", "gpt-text"]
    assert client.models_verified
    assert client.is_featured("gpt-6.3-astra") is True
    assert client.is_featured("gpt-old") is None
    request = backend.requests[0]
    assert request.url.path.endswith("/codex/models")
    assert request.headers["authorization"] == "Bearer tok"
    # Models the built-in table doesn't list still get a name and their abilities.
    assert model_catalog.display_name("openai_oauth:gpt-6.3-astra") == "GPT-6.3-Astra"
    assert model_catalog.capabilities("openai_oauth:gpt-6.3-astra")["vision"] is True
    assert model_catalog.capabilities("openai_oauth:gpt-text")["vision"] is False
    assert model_catalog.supports_tools("openai_oauth:gpt-6.3-astra")


async def test_the_built_in_list_is_only_a_fallback(backend):
    backend.handler = lambda request: httpx.Response(503, text="down")

    models = await backend.client.list_models()

    assert models == codex.DEFAULT_MODELS
    assert not backend.client.models_verified
    assert backend.client.is_featured(models[0]) is None


async def test_signing_in_as_someone_else_forgets_the_old_list(backend):
    client = backend.client
    await client.list_models()
    asked = len(backend.requests)

    client.reload_tokens()
    client._access_token = "tok2"
    await client.list_models()

    assert len(backend.requests) == asked + 1


async def test_sign_in_check_makes_no_chat_request(backend):
    ok, message = await backend.client.test_connection()

    assert (ok, message) == (True, "Signed in with ChatGPT")
    assert [r.url.path.rsplit("/", 1)[-1] for r in backend.requests] == ["models"]


async def test_sign_in_check_reports_an_expired_session(backend):
    backend.handler = lambda request: httpx.Response(401, json={"detail": "Unauthorized"})

    ok, message = await backend.client.test_connection()

    assert not ok and message == "OpenAI (Subscription) is not signed in"


async def _reply(client, model="gpt-6.3-astra"):
    chunks = [c async for c in client.stream_chat([{"role": "user", "content": "hi"}], model=model)]
    return "".join(c.delta_content or "" for c in chunks)


async def test_a_used_up_plan_is_reported_at_once_not_retried(backend):
    backend.handler = lambda request: httpx.Response(
        429,
        json={
            "error": {"type": "usage_limit_reached", "message": "The usage limit has been reached"}
        },
    )

    text = await _reply(backend.client)

    assert "**OpenAI (Subscription) usage limit reached.**" in text
    assert len(backend.requests) == 1  # waiting a few seconds wouldn't help


async def test_a_plain_rate_limit_is_retried_then_explained(backend):
    backend.handler = lambda request: httpx.Response(429, json={"detail": "Too many requests"})

    text = await _reply(backend.client)

    assert "**OpenAI (Subscription) rate limit reached.**" in text
    assert len(backend.requests) == 3


async def test_a_model_the_account_lacks_is_explained_and_hidden(backend):
    refusal = "The 'gpt-5.5' model is not supported when using Codex with a ChatGPT account."
    backend.handler = lambda request: httpx.Response(400, json={"detail": refusal})
    errors: list[str] = []
    backend.client._event_bus.subscribe(EVT_AI_ERROR, lambda error: errors.append(error))

    text = await _reply(backend.client, model="gpt-5.5")

    assert "`gpt-5.5` isn't available on this OpenAI (Subscription) account." in text
    assert refusal in text  # the backend's own reason, not "HTTP 400"
    assert model_availability.store().hidden("openai_oauth") == ["gpt-5.5"]
    assert errors == ["OpenAI (Subscription): model not available"]


async def test_an_expired_session_says_to_sign_in_again(backend):
    backend.handler = lambda request: httpx.Response(401, json={"detail": "Unauthorized"})

    text = await _reply(backend.client)

    assert "**OpenAI (Subscription) isn't signed in.**" in text
    assert "sign in again" in text


async def test_not_signed_in_never_reaches_the_backend(backend):
    backend.client._access_token = None

    text = await _reply(backend.client)

    assert "isn't signed in" in text
    assert backend.requests == []


def _sse(*events: dict) -> str:
    """A Responses stream body, one ``data:`` line per event."""
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events)


_CREATED = {"type": "response.created", "response": {"status": "in_progress"}}
_SAID_OK = {"type": "response.output_text.delta", "delta": "OK"}
_COMPLETED = {"type": "response.completed", "response": {"usage": {"total_tokens": 9}}}


def _chat_stream(backend, body: str) -> None:
    """The model list works; a chat request gets HTTP 200 with ``body`` as its stream."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json=_BACKEND_MODELS)
        return httpx.Response(200, text=body)

    backend.handler = handler


async def test_the_chat_check_is_one_small_request_to_the_model(backend):
    _chat_stream(backend, _sse(_CREATED, _SAID_OK, _COMPLETED))

    health = await backend.client.check_health()

    assert health.ok and health.model == "gpt-6.3-astra"
    chat = [r for r in backend.requests if r.url.path.endswith("/responses")]
    assert len(chat) == 1
    assert json.loads(chat[0].content)["model"] == "gpt-6.3-astra"


async def test_signed_in_but_no_chat_access_is_told_apart(backend):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json=_BACKEND_MODELS)
        return httpx.Response(403, json={"detail": "Your plan does not include Codex"})

    backend.handler = handler

    health = await backend.client.check_health()

    assert (health.signed_in, health.chat_ok) == (True, False)
    assert health.badge == "Access denied"
    assert "Your plan does not include Codex" in health.explanation


# ── HTTP 200 is not yet an answer ────────────────────────────────────
#
# The Responses stream reports most failures after the 200. The check
# used to stop at the status code, so all of these showed "Chat working".


async def test_a_200_stream_that_carries_an_error_fails_the_check(backend):
    failed = {
        "type": "response.failed",
        "response": {
            "status": "failed",
            "error": {"code": "server_error", "message": "The model is overloaded"},
        },
    }
    _chat_stream(backend, _sse(_CREATED, failed))

    health = await backend.client.check_health()

    assert (health.signed_in, health.chat_ok) == (True, False)
    assert health.state == "warning"
    assert "The model is overloaded" in health.explanation


async def test_a_usage_limit_reported_inside_the_stream_is_recognised(backend):
    error = {
        "type": "error",
        "code": "usage_limit_reached",
        "message": "The usage limit has been reached",
    }
    _chat_stream(backend, _sse(_CREATED, error))

    health = await backend.client.check_health()

    assert (health.signed_in, health.chat_ok) == (True, False)
    assert health.badge == "Limit reached"


async def test_an_empty_stream_is_not_a_reply(backend):
    """What the old test fed in, and what the old check called a success."""
    _chat_stream(backend, "data: {}\n\n")

    health = await backend.client.check_health()

    assert health.chat_ok is False
    assert "ended before the model answered" in health.explanation


async def test_a_stream_that_stops_before_any_text_is_not_a_reply(backend):
    _chat_stream(backend, _sse(_CREATED))

    health = await backend.client.check_health()

    assert health.chat_ok is False


async def test_a_response_that_finishes_with_no_text_is_not_a_reply(backend):
    _chat_stream(backend, _sse(_CREATED, _COMPLETED))

    health = await backend.client.check_health()

    assert health.chat_ok is False
    assert "without writing a reply" in health.explanation


async def test_a_reply_cut_off_before_any_text_is_not_a_reply(backend):
    cut = {
        "type": "response.incomplete",
        "response": {"incomplete_details": {"reason": "content_filter"}},
    }
    _chat_stream(backend, _sse(_CREATED, cut))

    health = await backend.client.check_health()

    assert health.chat_ok is False
    assert "content filter" in health.explanation


async def test_text_that_only_arrives_with_the_finished_response_counts(backend):
    done = {
        "type": "response.completed",
        "response": {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}]
        },
    }
    _chat_stream(backend, _sse(_CREATED, done))

    health = await backend.client.check_health()

    assert health.ok


async def test_a_model_refused_inside_the_stream_is_hidden_and_the_next_one_tried(backend):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json=_BACKEND_MODELS)
        if json.loads(request.content)["model"] == "gpt-6.3-astra":
            refused = {
                "type": "response.failed",
                "response": {
                    "error": {
                        "code": "model_not_found",
                        "message": "The model `gpt-6.3-astra` does not exist or you do not "
                        "have access to it.",
                    }
                },
            }
            return httpx.Response(200, text=_sse(_CREATED, refused))
        return httpx.Response(200, text=_sse(_CREATED, _SAID_OK, _COMPLETED))

    backend.handler = handler

    health = await backend.client.check_health()

    assert health.ok and health.model == "gpt-6.2-sol"
    assert backend.client.hidden_models() == ["gpt-6.3-astra"]


async def test_a_chat_reply_that_fails_mid_stream_says_so(backend):
    """The same failure in a real conversation used to be an empty reply."""
    failed = {
        "type": "response.failed",
        "response": {"error": {"code": "server_error", "message": "The model is overloaded"}},
    }
    backend.handler = lambda request: httpx.Response(
        200, text=_sse(_CREATED, {"type": "response.output_text.delta", "delta": "Half an"}, failed)
    )
    errors: list[str] = []
    backend.client._event_bus.subscribe(EVT_AI_ERROR, lambda error: errors.append(error))

    text = await _reply(backend.client)

    assert text.startswith("Half an")  # what arrived is kept
    assert "The model is overloaded" in text
    assert len(errors) == 1


async def test_a_chat_stream_with_nothing_in_it_says_so(backend):
    backend.handler = lambda request: httpx.Response(200, text="")

    text = await _reply(backend.client)

    assert "ended before the model answered" in text


async def test_a_chat_reply_cut_short_is_marked(backend):
    cut = {
        "type": "response.incomplete",
        "response": {"incomplete_details": {"reason": "max_output_tokens"}},
    }
    backend.handler = lambda request: httpx.Response(
        200, text=_sse(_CREATED, {"type": "response.output_text.delta", "delta": "Half an"}, cut)
    )

    text = await _reply(backend.client)

    assert text == "Half an\n\n*The reply was cut off before it finished (max output tokens).*"


async def test_a_normal_chat_reply_is_unchanged(backend):
    backend.handler = lambda request: httpx.Response(200, text=_sse(_CREATED, _SAID_OK, _COMPLETED))

    assert await _reply(backend.client) == "OK"


# ── Which account ────────────────────────────────────────────────────


def _token(account: str, plan: str) -> str:
    """An access token shaped like the real one: claims in a JWT body."""
    import base64

    claims = {
        "sub": "user-1",
        "https://api.openai.com/auth": {"chatgpt_account_id": account, "chatgpt_plan_type": plan},
    }
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def _sign_in(tmp_path, account: str, plan: str) -> None:
    from polyglot_ai.core.security import secure_write

    tokens = {"access_token": _token(account, plan), "refresh_token": "r", "account_id": account}
    secure_write(tmp_path / "auth.json", json.dumps({"tokens": tokens}))


async def test_the_plan_is_read_from_the_sign_in(backend, tmp_path):
    _sign_in(tmp_path, "acct-1", "plus")

    backend.client.reload_tokens()

    assert backend.client.account_label == "ChatGPT Plus"
    assert backend.client.account_key and "acct-1" not in backend.client.account_key


async def test_another_chatgpt_account_does_not_inherit_refused_models(backend, tmp_path):
    client = backend.client
    _sign_in(tmp_path, "acct-1", "plus")
    client.reload_tokens()
    model_availability.store().mark_unavailable(
        "openai_oauth", "gpt-6.3-astra", account=client.account_key
    )
    assert "gpt-6.3-astra" not in client.visible_models(await client.list_models())

    _sign_in(tmp_path, "acct-2", "pro")
    client.reload_tokens()

    assert "gpt-6.3-astra" in client.visible_models(await client.list_models())

    # ...and the first account's record is still there if they switch back.
    _sign_in(tmp_path, "acct-1", "plus")
    client.reload_tokens()
    assert client.hidden_models() == ["gpt-6.3-astra"]


async def test_upgrading_the_same_account_also_starts_clean(backend, tmp_path):
    client = backend.client
    _sign_in(tmp_path, "acct-1", "plus")
    client.reload_tokens()
    model_availability.store().mark_unavailable(
        "openai_oauth", "gpt-6.3-astra", account=client.account_key
    )

    _sign_in(tmp_path, "acct-1", "pro")
    client.reload_tokens()

    assert client.hidden_models() == []


async def test_refreshing_models_asks_again_and_forgets_refusals(backend):
    client = backend.client
    await client.list_models()
    model_availability.store().mark_unavailable(
        "openai_oauth", "gpt-6.3-astra", account=client.account_key
    )
    asked = len(backend.requests)
    changed: list[str] = []
    client._event_bus.subscribe(EVT_AI_MODELS_CHANGED, lambda provider: changed.append(provider))

    models = await client.refresh_models()

    assert len(backend.requests) == asked + 1  # not answered from the cache
    assert client.visible_models(models) == models
    assert changed == ["openai_oauth"]


@pytest.mark.parametrize(
    "ending",
    [
        (),
        ({"type": "response.failed", "response": {"error": {"message": "server failed"}}},),
        ({"type": "response.incomplete"},),
        ({"type": "error", "message": "quota exhausted"},),
    ],
)
async def test_probe_rejects_partial_text_followed_by_failure(backend, ending):
    _chat_stream(backend, _sse(_CREATED, _SAID_OK, *ending))
    health = await backend.client.check_health()
    assert health.chat_ok is False


async def test_probe_rejects_whitespace_only(backend):
    _chat_stream(
        backend, _sse(_CREATED, {"type": "response.output_text.delta", "delta": "  "}, _COMPLETED)
    )
    assert (await backend.client.check_health()).chat_ok is False


# ── Tools run only once the response has completed ───────────────────

_ASKED_FOR_A_TOOL = (
    {
        "type": "response.output_item.added",
        "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "file_read"},
    },
    {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"path":'},
    {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": ' "a.py"}'},
    {
        "type": "response.output_item.done",
        "item": {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "file_read",
            "arguments": '{"path": "a.py"}',
        },
    },
)


async def _tool_reply(backend, *ending):
    from polyglot_ai.core.ai.tool_streaming import ToolCallAccumulator

    backend.handler = lambda request: httpx.Response(
        200, text=_sse(_CREATED, *_ASKED_FOR_A_TOOL, *ending)
    )
    tools = [{"type": "function", "function": {"name": "file_read", "parameters": {}}}]
    chunks = [
        c
        async for c in backend.client.stream_chat(
            [{"role": "user", "content": "hi"}], model="gpt-6.3-astra", tools=tools
        )
    ]
    # Passed on only once the reply has ended, one way or another.
    assert any(c.tool_calls for c in chunks) == (chunks[-1].finish_reason != "error")
    taken = ToolCallAccumulator()
    for chunk in chunks:
        taken.take(chunk)
    return chunks, taken


async def test_a_tool_request_is_runnable_once_the_response_completes(backend):
    chunks, taken = await _tool_reply(backend, _COMPLETED)

    assert [c.finish_reason for c in chunks if c.finish_reason] == ["tool_calls"]
    calls = taken.finished_calls()
    assert [(call.function_name, call.arguments) for call in calls] == [
        ("file_read", '{"path": "a.py"}')
    ]


async def test_a_finished_call_is_not_runnable_before_the_response_is(backend):
    """Each call used to be marked runnable as it arrived, whatever came next."""
    chunks, taken = await _tool_reply(backend)

    assert not any(c.finish_reason == "tool_calls" for c in chunks)
    assert taken.finished_calls() == []
    assert "dropped before the reply was complete" in chunks[-1].delta_content


async def test_a_tool_request_in_a_response_cut_short_is_not_runnable(backend):
    cut = {
        "type": "response.incomplete",
        "response": {"incomplete_details": {"reason": "max_output_tokens"}},
    }
    chunks, taken = await _tool_reply(backend, cut)

    assert [c.finish_reason for c in chunks if c.finish_reason] == ["length"]
    assert taken.finished_calls() == []
    assert "ran out of output tokens" in taken.unfinished


async def test_a_tool_request_in_a_response_that_failed_is_not_runnable(backend):
    from polyglot_ai.core.ai.models import FINISH_ERROR

    failed = {
        "type": "response.failed",
        "response": {"error": {"code": "server_error", "message": "boom"}},
    }
    chunks, taken = await _tool_reply(backend, failed)

    assert chunks[-1].finish_reason == FINISH_ERROR
    assert taken.failed and taken.finished_calls() == []


# ── A text reply is whole only once the response has completed ───────


async def _text_reply_finishes(backend, *ending) -> list[str]:
    backend.handler = lambda request: httpx.Response(200, text=_sse(_CREATED, _SAID_OK, *ending))
    chunks = [
        c
        async for c in backend.client.stream_chat(
            [{"role": "user", "content": "hi"}], model="gpt-6.3-astra"
        )
    ]
    assert "OK" in "".join(c.delta_content or "" for c in chunks)
    return [c.finish_reason for c in chunks if c.finish_reason]


async def test_a_completed_text_reply_ends_with_stop(backend):
    assert await _text_reply_finishes(backend, _COMPLETED) == ["stop"]


async def test_a_text_stream_that_just_ends_gets_no_finish(backend):
    assert await _text_reply_finishes(backend) == []


async def test_a_response_that_completed_in_name_only_gets_no_finish(backend):
    unfinished = {"type": "response.completed", "response": {"status": "incomplete"}}

    assert await _text_reply_finishes(backend, unfinished) == []


@pytest.mark.parametrize(
    ("reason", "finish"),
    [("max_output_tokens", "length"), ("content_filter", "content_filter")],
)
async def test_a_text_reply_cut_short_says_which_way(backend, reason, finish):
    cut = {"type": "response.incomplete", "response": {"incomplete_details": {"reason": reason}}}

    assert await _text_reply_finishes(backend, cut) == [finish]


async def test_subscription_cache_tokens_are_part_of_total_prompt(backend):
    usage = dict(
        input_tokens=120,
        output_tokens=7,
        total_tokens=127,
        input_tokens_details=dict(cached_tokens=80),
    )
    chunks, _ = await _tool_reply(
        backend, {"type": "response.completed", "response": {"usage": usage}}
    )
    assert next(c.usage for c in chunks if c.usage) == dict(
        prompt_tokens=120, completion_tokens=7, total_tokens=127, cached_tokens=80
    )
