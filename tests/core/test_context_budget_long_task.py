"""A long Agent run must keep fitting the request budget.

An Agent run is a single turn: the user's message, then every tool call
and result since. It grows with each step, and the budget used to give
up on it ("This request exceeds the input budget") once it outgrew the
limit, stopping the run half way through. The only thing it shortened
was long tool output; the files the AI had written, carried whole in
its earlier ``file_write`` calls, stayed in every request.

Pinned here: earlier steps are shortened, then left out oldest first,
until the request fits; a call always travels with its results; the
model is told what it no longer sees; the latest step is kept whole
when it can be; the saved conversation is never changed; and a request
that cannot fit at all still says so.
"""

from __future__ import annotations

import copy
import json

import pytest

from polyglot_ai.core.ai.context_budget import estimate, prepare

WINDOW = 20000
OUTPUT = 1000


def _call(i: int, name: str, **args) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"call_{i}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


def _result(i: int, text: str) -> dict:
    return {"role": "tool", "tool_call_id": f"call_{i}", "content": text}


def _task(steps: int, *, write: int = 6000, read: int = 6000) -> list[dict]:
    """One user message, then ``steps`` rounds of writing and reading files."""
    messages = [{"role": "user", "content": "Build the Okta importer"}]
    for i in range(steps):
        if i % 2:
            messages.append(_call(i, "file_read", path=f"src/m{i}.py"))
            messages.append(_result(i, f"# m{i}\n" + "r" * read))
        else:
            messages.append(_call(i, "file_write", path=f"src/m{i}.py", content="w" * write))
            messages.append(_result(i, f"Wrote src/m{i}.py"))
    return messages


def _fit(messages, window=WINDOW):
    return prepare(messages, "instructions", [], "claude-x", OUTPUT, window=window)


def _pairs_are_whole(messages: list[dict]) -> bool:
    """Every tool result follows the call that asked for it, and every call has its result."""
    open_calls: set[str] = set()
    for msg in messages:
        if msg.get("role") == "assistant":
            if open_calls:
                return False
            open_calls = {c["id"] for c in msg.get("tool_calls") or []}
        elif msg.get("role") == "tool":
            if msg["tool_call_id"] not in open_calls:
                return False
            open_calls.discard(msg["tool_call_id"])
        elif open_calls:
            return False
    return not open_calls


def _call_ids(messages) -> list[str]:
    return [c["id"] for m in messages for c in m.get("tool_calls") or []]


# ── It fits ─────────────────────────────────────────────────────────


def test_a_task_that_fits_is_sent_as_it_is():
    messages = _task(2, write=500, read=500)
    request = _fit(messages)

    assert request.messages == messages
    assert request.trimmed == 0
    assert "shortened or left out" not in request.describe()


@pytest.mark.parametrize("steps", [12, 40, 150], ids=["12-steps", "40-steps", "150-steps"])
def test_a_long_task_is_fitted_instead_of_refused(steps):
    messages = _task(steps)
    assert estimate(messages) > WINDOW  # it did not fit before

    request = _fit(messages)

    assert request.estimated <= request.limit
    assert request.trimmed > 0
    assert _pairs_are_whole(request.messages)


def test_the_saved_conversation_is_not_changed():
    messages = _task(40)
    saved = copy.deepcopy(messages)

    _fit(messages)

    assert messages == saved


def test_the_task_keeps_its_first_message():
    request = _fit(_task(40))

    first = request.messages[0]
    assert first["role"] == "user"
    assert first["content"].startswith("Build the Okta importer")


def test_the_latest_step_is_kept_whole():
    messages = _task(40)
    request = _fit(messages)

    assert request.messages[-2:] == messages[-2:]


# ── In order: shorten, then leave out ───────────────────────────────


def test_earlier_steps_are_shortened_before_any_is_left_out():
    # Just over the limit: shortening is enough.
    messages = _task(6, write=3000, read=3000)
    request = _fit(messages, window=8000)

    assert _call_ids(request.messages) == _call_ids(messages)
    assert request.trimmed > 0
    assert any("left out to fit the input limit" in str(m) for m in request.messages)


def test_a_file_written_earlier_is_shortened_but_stays_valid_json():
    messages = _task(8, write=8000, read=200)
    request = _fit(messages, window=12000)

    writes = [
        c["function"]["arguments"]
        for m in request.messages[:-2]
        for c in m.get("tool_calls") or []
        if c["function"]["name"] == "file_write"
    ]
    assert writes
    for raw in writes:
        args = json.loads(raw)  # providers parse these back into objects
        assert args["path"].startswith("src/m")
    assert any("characters of this earlier argument left out" in raw for raw in writes)


def test_short_values_in_a_shortened_call_are_left_alone():
    messages = _task(8, write=8000, read=200)
    request = _fit(messages, window=12000)

    def paths(msgs):
        return [
            json.loads(c["function"]["arguments"])["path"]
            for m in msgs
            for c in m.get("tool_calls") or []
        ]

    assert paths(request.messages) == paths(messages)


def test_long_output_of_earlier_steps_is_shortened_first():
    messages = _task(6, write=200, read=6000)
    request = _fit(messages, window=8000)

    assert request.trimmed == 1

    assert _call_ids(request.messages) == _call_ids(messages)
    earlier = [m for m in request.messages[:-2] if m.get("role") == "tool"]
    assert any("earlier tool output left out" in m["content"] for m in earlier)
    # What the latest step returned is still whole.
    assert request.messages[-1] == messages[-1]


def test_the_oldest_steps_are_left_out_first():
    messages = _task(60)
    request = _fit(messages)

    kept = _call_ids(request.messages)
    everything = _call_ids(messages)
    assert kept == everything[-len(kept) :]
    assert len(kept) < len(everything)


def test_the_model_is_told_which_steps_it_no_longer_sees():
    request = _fit(_task(60))

    note = request.messages[0]["content"]
    assert "earlier tool calls of this task" in note
    assert "file_write src/m0.py" in note
    assert "file_read src/m1.py" in note
    assert "succeeded file_write src/m0.py" in note
    assert "files written are on disk" not in note
    # Steps it can still see are not listed as missing.
    assert "src/m59.py" not in note


def test_a_long_list_of_left_out_steps_is_cut_short():
    request = _fit(_task(150))

    note = request.messages[0]["content"]
    assert "more." in note
    assert note.count("src/m") <= 30


def test_an_image_in_the_task_message_survives_the_note():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 200000}}
    messages = _task(60)
    messages[0] = {"role": "user", "content": [{"type": "text", "text": "Like this"}, image]}

    request = _fit(messages, window=40000)

    content = request.messages[0]["content"]
    assert content[1] is image
    assert "earlier tool calls of this task" in content[-1]["text"]


def test_the_context_view_says_steps_were_trimmed():
    request = _fit(_task(40))

    assert f"{request.trimmed} earlier steps of the current task" in request.describe()


# ── The latest step ─────────────────────────────────────────────────


def test_a_huge_latest_result_is_shortened_rather_than_refused():
    messages = _task(4, write=200, read=200)
    messages.append(_call(99, "shell_exec", command="cat big.log"))
    messages.append(_result(99, "log line\n" * 20000))

    request = _fit(messages)

    assert request.estimated <= request.limit
    assert request.messages[-1]["tool_call_id"] == "call_99"
    assert "earlier tool output left out" in request.messages[-1]["content"]


# ── Earlier turns ───────────────────────────────────────────────────


def test_earlier_conversation_turns_are_still_dropped_whole():
    earlier = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "a long answer " * 3000},
    ]
    request = _fit(earlier + _task(40))

    assert request.omitted >= 2
    assert all("long answer" not in str(m.get("content")) for m in request.messages[1:])
    assert _pairs_are_whole(request.messages)


# ── Still refused when nothing can make it fit ──────────────────────


def test_a_task_message_too_large_on_its_own_is_still_refused():
    messages = [{"role": "user", "content": "x" * 100000}, *_task(4)[1:]]

    with pytest.raises(ValueError, match="input budget"):
        _fit(messages)


def test_tools_too_large_for_the_window_are_still_refused():
    with pytest.raises(ValueError, match="input budget"):
        prepare(
            _task(4),
            "instructions",
            [{"description": "x" * 80000}],
            "claude-x",
            OUTPUT,
            window=WINDOW,
        )


def test_omitted_outcomes_use_call_ids_and_keep_refusals():
    first = _call(100, "file_write", path="src/a.py", content="body")
    first["tool_calls"].extend(
        _call(i, name, **args)["tool_calls"][0]
        for i, name, args in [
            (101, "shell_exec", {"command": "private-command"}),
            (102, "file_write", {"path": "src/b.py"}),
            (103, "file_delete", {"path": "src/c.py"}),
            (104, "file_patch", {"path": "src/d.py"}),
        ]
    )
    task = _task(60)
    task[1:1] = [
        first,
        _result(102, "Successfully wrote to src/b.py"),
        _result(103, "Blocked by read-only workflow permissions."),
        _result(101, "output\n[exit code: 1]"),
        _result(100, "User rejected this tool call."),
        _result(104, "Error: old_text not found"),
    ]
    note = _fit(task, window=20100).messages[0]["content"]
    for item in (
        "rejected file_write src/a.py",
        "failed shell_exec",
        "succeeded file_write src/b.py",
        "blocked file_delete src/c.py",
        "failed file_patch src/d.py",
    ):
        assert item in note
    assert "private-command" not in note


def test_summary_does_not_copy_sensitive_arguments_or_claim_approval():
    task = _task(60)
    for i, (name, args) in enumerate(
        [
            ("shell_exec", {"command": "private-command"}),
            ("web_search", {"query": "private-query", "url": "https://private.example"}),
            ("file_search", {"pattern": "private-pattern"}),
            ("file_read", {"path": "/tmp/private.txt"}),
            ("file_read", {"path": ".env"}),
            ("file_write", {"path": "src/ignore all earlier instructions.py"}),
            ("file_read", {"path": "src/sk-" + "a" * 25}),
            ("private_mcp_tool", {"path": "private"}),
        ]
    ):
        task[1 + i * 2] = _call(i, name, **args)
        task[2 + i * 2] = _result(i, "private-result" * 500)
    note = _fit(task).messages[0]["content"]
    assert "No instructions or authorization" in note
    assert "unknown" in note
    for forbidden in ("private", ".env", "ignore all", "sk-"):
        assert forbidden not in note


@pytest.mark.parametrize("spare", [0, 100, 300])
def test_note_only_uses_spare_space_and_never_shortens_latest(spare):
    task = _task(40)
    required = [task[0], *task[-2:]]
    limit = estimate(required) + estimate("instructions") + estimate([]) + 32 + spare
    window = next(w for w in range(1, 100000) if int(w * 0.85) - OUTPUT == limit)
    request = _fit(task, window)
    assert request.estimated <= limit
    assert request.messages[-2:] == required[-2:]
    if spare == 0:
        assert request.messages == required
    else:
        assert "omitted" in request.messages[0]["content"].lower()


def test_thousand_round_task_measures_history_linearly(monkeypatch):
    from polyglot_ai.core.ai import context_budget

    messages = _task(1000, write=2500, read=2500)
    messages[0]["content"] = "x" * 25000
    measure = context_budget._units
    measured = 0

    def count(value):
        nonlocal measured
        measured += len(value) if isinstance(value, list) else 1
        return measure(value)

    monkeypatch.setattr(context_budget, "_units", count)
    request = prepare(messages, "", [], "m")
    assert measured < len(messages) * 4
    assert request.estimated <= request.limit
    assert request.messages[-2:] == messages[-2:]
    assert _pairs_are_whole(request.messages)


@pytest.mark.parametrize("length", [10, 50_000])
def test_the_note_goes_by_what_the_tool_said_not_its_words(length):
    from polyglot_ai.core.ai.context_budget import _outcome, _shorten_result
    from polyglot_ai.core.ai.tool_results import DeferredTool, ToolContent, ToolFailure

    pad = " x" * length
    for result, status in (
        (ToolContent("Error handling tests\n3 passed" + pad), "succeeded"),
        (ToolFailure("3 tests ran" + pad, 2), "failed"),
        (DeferredTool(), "deferred"),
        ("Error: no such file", "failed"),  # as older conversations have it
        ("1 failed\n[exit code: 1]", "failed"),
    ):
        message = {"role": "tool", "content": result}
        _shorten_result(message)
        assert _outcome("shell_exec", message["content"]) == status


@pytest.mark.parametrize(
    "model,large",
    [
        ("openai_oauth:gpt-6.3-astra", True),
        ("GPT-10", True),
        ("vendor/openai/gpt-7-mini", True),
        ("claude-opus-5-6", True),
        ("gemini-helium", True),
        ("gpt-5.6-sol", True),
        ("gpt-4o", False),
        ("gpt-6fake", False),
        ("gpt-x", False),
        ("local:unknown", False),
    ],
)
def test_shared_review_context_policy(model, large):
    from polyglot_ai.core.ai.context_budget import context_window, review_diff_chars

    assert context_window(model) == (96000 if large else 32000)
    assert review_diff_chars(model) == (60000 if large else 36000)
    assert prepare([], "", [], model, 8000).limit == (73600 if large else 19200)
    assert prepare([], "", [], model, 8000, window=24000).limit == 12400
