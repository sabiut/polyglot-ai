"""The reviewer's own read-only agent for one review round.

Pinned here: only reading tools are offered and run (anything else is
refused); ``loop_changes`` answers from the loop's diff; the tool rounds
are capped and the verdict then asked for; a reply without a readable
verdict is asked once more for the JSON; and a failed request says what
kind of failure it was.
"""

from __future__ import annotations

import json

import pytest

from polyglot_ai.core.ai.models import StreamChunk
from polyglot_ai.core.ai.tools.definitions import TOOL_DEFINITIONS
from polyglot_ai.core.review.loop_reviewer import (
    MAX_TOOL_ROUNDS,
    READ_TOOLS,
    ReviewerFailed,
    run_review,
    tool_definitions,
)

VERDICT = json.dumps({"verdict": "approve", "summary": "Looks right."})


def _call(i: int, name: str, **args) -> StreamChunk:
    return StreamChunk(
        tool_calls=[
            {"index": 0, "id": f"c{i}", "function": {"name": name, "arguments": json.dumps(args)}}
        ],
        finish_reason="tool_calls",
    )


class _Reviewer:
    """Plays ``script``: each item is a chunk list for one request."""

    def __init__(self, script):
        self.script = list(script)
        self.requests: list[dict] = []

    async def stream_chat(self, *, messages, model, tools=None, system_prompt=None, **kw):
        self.requests.append({"messages": messages, "tools": tools, "system": system_prompt, **kw})
        chunks = (
            self.script.pop(0)
            if self.script
            else [StreamChunk(delta_content=VERDICT, finish_reason="stop")]
        )
        for chunk in chunks:
            yield chunk


async def _review(provider, *, ran=None, changes=None, **kw):
    ran = [] if ran is None else ran

    async def execute(name, arguments):
        ran.append((name, json.loads(arguments)))
        return f"contents for {name}"

    return await run_review(
        provider,
        "gpt-x",
        "SYSTEM",
        "REQUEST",
        tools=tool_definitions(TOOL_DEFINITIONS),
        execute=execute,
        loop_changes=changes or (lambda path: f"diff of {path or 'everything'}"),
        **kw,
    )


def test_only_reading_tools_are_offered():
    names = [t["function"]["name"] for t in tool_definitions(TOOL_DEFINITIONS)]
    assert set(names) == {*READ_TOOLS, "loop_changes"}
    assert not {"file_write", "file_patch", "shell_exec", "git_commit", "file_delete"} & set(names)


@pytest.mark.asyncio
async def test_a_verdict_straight_away():
    provider = _Reviewer(
        [[StreamChunk(delta_content="All fine.\n" + VERDICT, finish_reason="stop")]]
    )
    result = await _review(provider)
    assert result.reply.verdict == "approve"
    assert provider.requests[0]["system"] == "SYSTEM"
    assert provider.requests[0]["messages"][0] == {"role": "user", "content": "REQUEST"}
    assert provider.requests[0]["temperature"] == 0.1


@pytest.mark.asyncio
async def test_reading_tools_run_and_their_results_go_back():
    provider = _Reviewer(
        [
            [_call(1, "file_read", path="src/a.py")],
            [_call(2, "loop_changes", path="src/a.py")],
            [StreamChunk(delta_content=VERDICT, finish_reason="stop")],
        ]
    )
    ran = []
    result = await _review(provider, ran=ran)

    assert ran == [("file_read", {"path": "src/a.py"})]
    last = provider.requests[-1]["messages"]
    assert {"role": "tool", "tool_call_id": "c1", "content": "contents for file_read"} in last
    assert {"role": "tool", "tool_call_id": "c2", "content": "diff of src/a.py"} in last
    assert [name for name, *_ in result.tool_log] == ["file_read", "loop_changes"]
    assert result.reply.verdict == "approve"


@pytest.mark.asyncio
async def test_a_tool_that_changes_things_is_refused():
    provider = _Reviewer(
        [
            [_call(1, "file_write", path="a.py", content="x")],
            [StreamChunk(delta_content=VERDICT, finish_reason="stop")],
        ]
    )
    ran = []
    await _review(provider, ran=ran)

    assert ran == []
    tool_reply = provider.requests[-1]["messages"][-1]
    assert "not available to the reviewer" in tool_reply["content"]


@pytest.mark.asyncio
async def test_the_tool_rounds_are_capped_and_the_verdict_asked_for():
    reads = [[_call(i, "file_read", path=f"f{i}.py")] for i in range(3)]
    provider = _Reviewer([*reads, [StreamChunk(delta_content=VERDICT, finish_reason="stop")]])
    ran = []
    result = await _review(provider, ran=ran, max_tool_rounds=3)

    assert len(ran) == 3
    asked = provider.requests[-1]["messages"][-1]
    assert asked["role"] == "user" and "used all your tool calls" in asked["content"]
    assert result.reply.verdict == "approve"


@pytest.mark.asyncio
async def test_calls_after_the_cap_are_not_run():
    provider = _Reviewer([[_call(i, "file_read", path=f"f{i}.py")] for i in range(5)])
    ran = []
    result = await _review(provider, ran=ran, max_tool_rounds=2)

    assert len(ran) == 2
    assert result.reply is None  # it never gave a verdict
    assert len(provider.requests) == 4  # 2 rounds, the verdict asked for, the JSON asked for


def test_the_default_cap():
    assert MAX_TOOL_ROUNDS == 12


@pytest.mark.asyncio
async def test_a_reply_without_a_verdict_is_asked_once_for_json():
    provider = _Reviewer(
        [
            [StreamChunk(delta_content="It looks fine to me.", finish_reason="stop")],
            [StreamChunk(delta_content=VERDICT, finish_reason="stop")],
        ]
    )
    result = await _review(provider)
    assert result.reply.verdict == "approve"
    assert "JSON object only" in provider.requests[-1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_a_second_unreadable_reply_gives_no_verdict():
    provider = _Reviewer([[StreamChunk(delta_content="hmm", finish_reason="stop")]] * 2)
    result = await _review(provider)
    assert result.reply is None
    assert result.text == "hmm"
    assert len(provider.requests) == 2


@pytest.mark.asyncio
async def test_a_failure_says_what_kind_it_was():
    failing = StreamChunk(
        delta_content="Allowance used up", finish_reason="error", error_kind="usage_limit"
    )
    with pytest.raises(ReviewerFailed) as caught:
        await _review(_Reviewer([[failing]]))
    assert caught.value.kind == "usage_limit"


@pytest.mark.asyncio
async def test_tokens_are_counted():
    provider = _Reviewer(
        [
            [
                _call(1, "file_read", path="a"),
                StreamChunk(usage={"prompt_tokens": 100, "completion_tokens": 10}),
            ],
            [
                StreamChunk(
                    delta_content=VERDICT,
                    finish_reason="stop",
                    usage={"prompt_tokens": 150, "completion_tokens": 40},
                )
            ],
        ]
    )
    result = await _review(provider)
    assert (result.tokens_in, result.tokens_out) == (250, 50)
    assert result.requests == [(100, 10), (150, 40)]


@pytest.mark.asyncio
async def test_status_is_reported_per_tool_call():
    seen = []
    provider = _Reviewer(
        [
            [_call(1, "file_search", pattern="retry")],
            [StreamChunk(delta_content=VERDICT, finish_reason="stop")],
        ]
    )
    await _review(provider, on_status=seen.append)
    assert seen == ["Searching retry..."]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["length", "content_filter", None, "tool_calls"])
async def test_early_or_tool_only_finish_cannot_approve(reason):
    with pytest.raises(ReviewerFailed):
        await _review(_Reviewer([[StreamChunk(delta_content=VERDICT, finish_reason=reason)]]))


@pytest.mark.asyncio
async def test_verdict_with_calls_after_cap_is_not_used():
    call = _call(1, "file_read", path="a")
    call.delta_content = VERDICT
    result = await _review(_Reviewer([[call], [call]]), max_tool_rounds=0)
    assert result.reply is None


@pytest.mark.asyncio
async def test_retry_keeps_request_after_large_tool_results(monkeypatch):
    from polyglot_ai.core.ai import context_budget

    prepare = context_budget.prepare
    monkeypatch.setattr(
        context_budget, "prepare", lambda *args, **kwargs: prepare(*args, window=13_000, **kwargs)
    )
    provider = _Reviewer(
        [
            [_call(1, "loop_changes", path="a", scope="cumulative")],
            [StreamChunk(delta_content="oops", finish_reason="stop")],
        ]
    )
    scopes = []

    def changes(path, scope):
        scopes.append(scope)
        return "z" * 100000

    result = await _review(provider, changes=changes, max_tool_rounds=1)
    assert result.reply.verdict == "approve"
    assert scopes == ["cumulative"]
    for request in provider.requests:
        assert "REQUEST" in request["messages"][0]["content"]
        assert all("origin" not in msg for msg in request["messages"])


@pytest.mark.asyncio
async def test_long_patch_can_be_read_in_pages():
    reviewer = _Reviewer(
        [[_call(1, "loop_changes", path="a")], [_call(2, "loop_changes", path="a", offset=12000)]]
    )
    await _review(reviewer, changes=lambda path: "x" * 12000 + "tail")
    assert "offset 12000" in reviewer.requests[1]["messages"][-1]["content"]
    assert reviewer.requests[2]["messages"][-1]["content"] == "tail"


# ── One more question about a readable verdict ──────────────────────

BARE = json.dumps(
    {"verdict": "changes_requested", "findings": [{"title": "No limit", "severity": "high"}]}
)
BACKED = json.dumps(
    {
        "verdict": "changes_requested",
        "findings": [{"title": "No limit", "severity": "high", "evidence": "while True:"}],
    }
)


def _ask_once(reply):
    return "" if all(f.get("evidence") for f in reply.findings) else "Quote the lines."


@pytest.mark.asyncio
async def test_a_follow_up_question_is_asked_once_and_its_answer_used():
    provider = _Reviewer(
        [
            [StreamChunk(delta_content=BARE, finish_reason="stop")],
            [StreamChunk(delta_content=BACKED, finish_reason="stop")],
        ]
    )
    result = await _review(provider, follow_up=_ask_once)

    assert result.reply.findings[0]["evidence"] == "while True:"
    assert len(provider.requests) == 2
    asked = provider.requests[1]["messages"][-2:]
    assert asked[0] == {"role": "assistant", "content": BARE}
    assert asked[1]["role"] == "user" and asked[1]["content"] == "Quote the lines."


@pytest.mark.asyncio
async def test_no_follow_up_when_there_is_nothing_to_ask():
    provider = _Reviewer([[StreamChunk(delta_content=BACKED, finish_reason="stop")]])
    result = await _review(provider, follow_up=_ask_once)
    assert result.reply.findings[0]["evidence"] and len(provider.requests) == 1


@pytest.mark.asyncio
async def test_an_unreadable_answer_leaves_the_first_verdict_standing():
    provider = _Reviewer(
        [
            [StreamChunk(delta_content=BARE, finish_reason="stop")],
            [StreamChunk(delta_content="I stand by it.", finish_reason="stop")],
        ]
    )
    result = await _review(provider, follow_up=_ask_once)

    assert result.reply is not None and result.reply.findings[0]["title"] == "No limit"
    assert result.text == BARE
    assert len(provider.requests) == 2  # asked once, never again


@pytest.mark.asyncio
async def test_the_answer_cannot_go_back_to_reading_files():
    provider = _Reviewer(
        [
            [StreamChunk(delta_content=BARE, finish_reason="stop")],
            [_call(1, "file_read", path="src/a.py")],
        ]
    )
    ran = []
    result = await _review(provider, ran=ran, follow_up=_ask_once)

    assert ran == [] and result.reply is not None and len(provider.requests) == 2


# ── Finding related files ───────────────────────────────────────────


def test_the_file_finder_is_offered_only_on_request():
    names = [t["function"]["name"] for t in tool_definitions(TOOL_DEFINITIONS)]
    assert "related_files" not in names
    names = [t["function"]["name"] for t in tool_definitions(TOOL_DEFINITIONS, related_files=True)]
    assert names[-1] == "related_files" and "file_write" not in names


@pytest.mark.asyncio
async def test_the_file_finder_is_answered_like_the_other_tools():
    provider = _Reviewer(
        [
            [_call(1, "related_files", query="upload retries")],
            [StreamChunk(delta_content=VERDICT, finish_reason="stop")],
        ]
    )
    ran, seen = [], []

    async def execute(name, arguments):
        ran.append((name, json.loads(arguments)))
        return "src/upload.py\ntests/test_upload.py"

    result = await run_review(
        provider,
        "gpt-x",
        "SYSTEM",
        "REQUEST",
        tools=tool_definitions(TOOL_DEFINITIONS, related_files=True),
        execute=execute,
        loop_changes=lambda path: "",
        on_status=seen.append,
    )

    assert ran == [("related_files", {"query": "upload retries"})]
    assert provider.requests[-1]["messages"][-1]["content"].startswith("src/upload.py")
    assert seen == ["Finding files about upload retries..."]
    assert result.reply.verdict == "approve"


@pytest.mark.asyncio
async def test_the_file_finder_is_refused_when_it_was_not_offered():
    provider = _Reviewer([[_call(1, "related_files", query="x")]])
    ran = []
    await _review(provider, ran=ran)
    assert ran == []
    assert "not available to the reviewer" in provider.requests[-1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_evidence_followup_does_not_drop_an_unfinished_requirement():
    requirement = {"text": "Add docs", "status": "missing", "note": "README unchanged"}
    first = json.dumps(dict(json.loads(BARE), requirements=[requirement]))
    provider = _Reviewer(
        [
            [StreamChunk(delta_content=first, finish_reason="stop")],
            [StreamChunk(delta_content=VERDICT, finish_reason="stop")],
        ]
    )
    result = await _review(provider, follow_up=_ask_once)
    assert result.reply.requirements == [requirement]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["", "Same branch is unreachable after the guard"])
async def test_backed_finding_requires_explicit_reason_to_withdraw(reason):
    correction = json.dumps(
        dict(verdict="approve", findings=[], withdrawals=[dict(id="N1", reason=reason)])
    )
    provider = _Reviewer(
        [[StreamChunk(delta_content=body, finish_reason="stop")] for body in (BACKED, correction)]
    )
    result = await _review(provider, follow_up=lambda _: "Correct R1")
    assert bool(result.reply.findings) == (not reason)
    assert "withdrawals" in provider.requests[-1]["messages"][-1]["content"]
    if reason:
        assert reason in result.reply.summary


@pytest.mark.asyncio
@pytest.mark.parametrize("note", ["", "  ", "The new guard prevents this path"])
async def test_correction_withdrawal_of_prior_finding_needs_reason(note):
    def message(status, reason):
        return [
            StreamChunk(
                delta_content=json.dumps(
                    dict(verdict="approve", previous=[dict(id="F1", status=status, note=reason)])
                ),
                finish_reason="stop",
            )
        ]

    provider = _Reviewer([message("open", "Still broken"), message("withdrawn", note)])
    result = await _review(provider, follow_up=lambda _: "Correct citation")
    assert result.reply.previous[0]["status"] == ("withdrawn" if note.strip() else "open")


@pytest.mark.asyncio
async def test_fitted_request_and_delivered_pages_are_credited():
    from polyglot_ai.core.review.loop_changes import Changes, FileChange
    from polyglot_ai.core.review.loop_reviewer import PatchDelivery

    changes = Changes(
        [FileChange("added", path) for path in ("a", "b", "c")],
        {"a": "REQUEST", "b": "retrieved patch", "c": "unseen"},
    )
    delivery = PatchDelivery(changes, Changes(), {})
    reviewer = _Reviewer([[_call(1, "loop_changes", path="b", scope="cumulative")]])
    await _review(
        reviewer,
        changes=lambda path, scope: changes.for_path(path),
        on_prompt=delivery.prompt,
        on_delivery=delivery.tool,
    )
    assert set(delivery.coverage) == {"a", "b"}


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [0, 2])
async def test_retry_omitted_patches_once_within_tool_budget(budget):
    from polyglot_ai.core.review.loop_changes import Changes, FileChange
    from polyglot_ai.core.review.loop_reviewer import PatchDelivery

    changes = Changes([FileChange("added", "a")], {"a": "omitted patch"})
    delivery = PatchDelivery(changes, Changes(), {})
    provider = _Reviewer(
        [
            [StreamChunk(delta_content=VERDICT, finish_reason="stop")],
            [_call(1, "loop_changes", path="a", scope="cumulative")],
        ]
    )
    await _review(
        provider,
        max_tool_rounds=budget,
        changes=lambda path, scope: changes.for_path(path),
        request_missing=delivery.request_missing,
        on_delivery=delivery.tool,
    )
    assert len(provider.requests) == (3 if budget else 1)
    assert delivery.snapshot() == (changes.fingerprints() if budget else {"a": "omitted"})


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["", "unreadable verdict", None])
async def test_coverage_retry_requires_fresh_verdict(last):
    from polyglot_ai.core.review.loop_changes import Changes, FileChange
    from polyglot_ai.core.review.loop_reviewer import PatchDelivery

    changes = Changes([FileChange("added", "a")], {"a": "new evidence"})
    delivery = PatchDelivery(changes, Changes(), {})
    provider = _Reviewer(
        [
            [StreamChunk(delta_content=VERDICT, finish_reason="stop")],
            [_call(1, "loop_changes", path="a", scope="cumulative")],
            [_call(2, "loop_changes", path="a")]
            if last is None
            else [StreamChunk(delta_content=last, finish_reason="stop")],
        ]
    )
    result = await _review(
        provider,
        max_tool_rounds=1,
        changes=lambda path, scope: changes.for_path(path),
        request_missing=delivery.request_missing,
        on_delivery=delivery.tool,
    )
    assert delivery.snapshot() == changes.fingerprints()
    assert result.reply is None and result.text != VERDICT


def _batch(count):
    return [
        StreamChunk(
            tool_calls=[
                {
                    "index": i,
                    "id": f"r{i}",
                    "function": {
                        "name": "loop_changes",
                        "arguments": json.dumps({"path": f"p{i}"}),
                    },
                }
                for i in range(count)
            ],
            finish_reason="tool_calls",
        )
    ]


@pytest.mark.asyncio
async def test_large_reviewer_batch_gpt6_keeps_all_eight_patches():
    provider = _Reviewer([_batch(8)])
    deliveries = []
    result = await run_review(
        provider,
        "gpt-6.3-astra",
        "review",
        "request" + "x" * 59000,
        tools=tool_definitions(TOOL_DEFINITIONS),
        execute=None,
        loop_changes=lambda path: path + "y" * 11980,
        on_delivery=lambda call, original, sent: deliveries.append(sent == original),
    )
    assert result.reply.verdict == "approve"
    assert deliveries == [True] * 8
    assert result.metrics[-1]["input_limit"] == 73600


@pytest.mark.asyncio
async def test_reviewer_context_large_batch_preserves_pairs_and_credit():
    provider = _Reviewer([_batch(40)])
    delivered = []
    result = await run_review(
        provider,
        "small",
        "system",
        "task" + "x" * 26000,
        tools=tool_definitions(TOOL_DEFINITIONS),
        execute=None,
        loop_changes=lambda path: path + "z" * 10000,
        on_delivery=lambda call, original, sent: delivered.append((original, sent)),
    )
    messages = provider.requests[-1]["messages"]
    assert len(delivered) == 40 and all(sent != orig for orig, sent in delivered)
    assert any("Read omitted" in sent for _, sent in delivered)
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == [
        c["id"] for c in messages[1]["tool_calls"]
    ]
    assert result.metrics[-1]["estimated_input"] <= 19200
    assert result.metrics[-1]["compacted"]


def _too_big():
    return [
        StreamChunk(finish_reason="error", error_kind="context", delta_content="private marker")
    ]


@pytest.mark.asyncio
async def test_reviewer_context_provider_retry_preserves_progress():
    provider = _Reviewer([_batch(2), _too_big()])
    reads = []
    deliveries = []

    def read(path):
        reads.append(path)
        return path + "x" * 11500

    result = await _review(
        provider, changes=read, on_delivery=lambda call, orig, sent: deliveries.append(sent)
    )
    assert result.reply.verdict == "approve" and len(provider.requests) == 3
    assert reads == ["p0", "p1"] and len(deliveries) == 2
    assert len(str(provider.requests[2])) < len(str(provider.requests[1]))
    assert len(result.requests) == 2 and result.metrics[-1]["context_retries"] == 1
    assert all(req["messages"][0]["content"].startswith("REQUEST") for req in provider.requests)


@pytest.mark.asyncio
async def test_reviewer_context_recovery_bounded_and_private():
    provider = _Reviewer([_too_big() for _ in range(5)])

    def render(percent):
        return "fixed request" + "z" * (percent * 500)

    with pytest.raises(ReviewerFailed, match="context exhausted") as caught:
        await run_review(
            provider,
            "gpt-6.3",
            "system",
            render(100),
            resize_prompt=render,
            tools=[],
            execute=None,
            loop_changes=None,
        )
    assert caught.value.kind == "context" and "private marker" not in str(caught.value)
    lengths = [len(req["messages"][0]["content"]) for req in provider.requests]
    assert len(lengths) == 3 and lengths[0] > lengths[1] > lengths[2]


@pytest.mark.asyncio
async def test_reviewer_context_never_drops_required_task_or_images():
    provider = _Reviewer([])
    with pytest.raises(ReviewerFailed, match="Required content") as caught:
        await run_review(
            provider, "small", "system", "secret" * 30000, tools=[], execute=None, loop_changes=None
        )
    assert "secret" not in str(caught.value)
    assert provider.requests == []


@pytest.mark.asyncio
async def test_reviewer_context_rechecks_checkout_before_retry():
    provider = _Reviewer([_too_big()])

    async def checkout():
        if provider.requests:
            raise RuntimeError("changed checkout")

    with pytest.raises(RuntimeError, match="changed checkout"):
        await run_review(
            provider,
            "gpt-6",
            "system",
            "q" * 30000,
            tools=[],
            execute=None,
            loop_changes=None,
            resize_prompt=lambda percent: "q" * (300 * percent),
            check_checkout=checkout,
        )
    assert len(provider.requests) == 1


@pytest.mark.asyncio
async def test_reviewer_context_reserve_preserves_images_and_fixed_text():
    from polyglot_ai.core.ai.models import Attachment

    image = Attachment("not-opened", "shot.png", "image/png", 3, image_data=b"abc")

    def render(percent):
        return "Check R1, R2 and F1.\n" + "a" * (600 * percent)

    provider = _Reviewer([])
    result = await run_review(
        provider,
        "small",
        "system",
        render(100),
        tools=[],
        execute=None,
        loop_changes=None,
        images=[image],
        resize_prompt=render,
    )
    parts = provider.requests[0]["messages"][0]["content"]
    assert parts[0]["text"].startswith("Check R1, R2 and F1.")
    assert parts[1]["image_url"]["url"] == "data:image/png;base64,YWJj"
    assert result.metrics[0]["estimated_input"] <= 19200 - 6400
    assert result.metrics[0]["saved_tokens"] > 0


def test_reviewer_context_resume_prioritizes_missing_without_credit():
    from polyglot_ai.core.review.loop_changes import Changes, FileChange
    from polyglot_ai.core.review.loop_reviewer import PatchDelivery

    changes = Changes(
        [FileChange("added", p) for p in ("seen", "next")], {"seen": "x" * 300, "next": "y" * 310}
    )
    sent = changes.render(590, deprioritize={"seen"})
    assert "y" * 310 in sent and "x" * 300 not in sent
    delivery = PatchDelivery(changes, changes, {})
    delivery.prompt(sent)
    assert delivery.snapshot()["seen"] == "omitted"


@pytest.mark.asyncio
async def test_context_retry_keeps_required_input_above_reduction_target():
    provider = _Reviewer([_too_big()])
    required = "T" * 12000

    def render(percent):
        return required + "D" * (20 * percent)

    result = await run_review(
        provider,
        "gpt-6",
        "sys",
        render(100),
        tools=[],
        execute=None,
        loop_changes=None,
        resize_prompt=render,
    )
    assert result.reply.verdict == "approve"
    assert [req["messages"][0]["content"] for req in provider.requests] == [render(100), required]
    assert result.metrics[0]["context_retries"] == 1


@pytest.mark.asyncio
async def test_context_retry_never_resends_irreducible_input():
    provider = _Reviewer([_too_big()])
    with pytest.raises(ReviewerFailed, match="context exhausted"):
        await _review(provider)
    assert len(provider.requests) == 1


def test_context_resume_missing_before_twenty_previously_read_large_files():
    from polyglot_ai.core.review.loop_changes import Changes, FileChange
    from polyglot_ai.core.review.loop_reviewer import PatchDelivery

    paths = [f"file{i:02}.py" for i in range(21)]
    changes = Changes(
        [FileChange("modified", p) for p in paths], {p: p + "x" * 61000 for p in paths}
    )
    hints = changes.fingerprints()
    del hints[paths[-1]]
    delivery = PatchDelivery(changes, changes, {}, hints=hints)
    delivery.prompt(changes.render(60000, deprioritize=delivery.seen))
    for message in (delivery.resume_note(), delivery.request_missing()):
        assert message.index(paths[-1]) < message.index(paths[0])
    assert set(delivery.snapshot().values()) == {"omitted"}


def test_context_resume_offsets_guide_only_matching_patches_and_never_grant_credit():
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.review.loop_changes import Changes, FileChange
    from polyglot_ai.core.review.loop_reviewer import PatchDelivery, CHANGES_PAGE

    text = "a" * CHANGES_PAGE + "b" * CHANGES_PAGE + "c"
    changes = Changes([FileChange("added", "p")], {"p": text})

    def send(delivery, start):
        call = ToolCall("id", "loop_changes", json.dumps({"path": "p", "offset": start}))
        page = text[start : start + CHANGES_PAGE]
        delivery.tool(call, page, page)

    first = PatchDelivery(changes, changes, {})
    send(first, 0)
    hints, offsets = first.checkpoint()
    assert offsets == {"p": CHANGES_PAGE}
    second = PatchDelivery(changes, changes, {}, hints=hints, offsets=offsets)
    assert str(CHANGES_PAGE) in second.request_missing()
    assert second.snapshot() == {"p": "omitted"}
    send(second, CHANGES_PAGE)
    assert second.snapshot()["p"].startswith("partial:")
    assert second.checkpoint()[1] == {"p": 2 * CHANGES_PAGE}
    changes.patches["p"] += "new"
    stale = PatchDelivery(changes, changes, {}, hints=hints, offsets=offsets)
    assert not stale.resume_note() and not stale.offsets


def test_context_resume_prioritizes_cumulative_followup_separately_from_coverage():
    from polyglot_ai.core.review.loop_changes import Changes, FileChange

    changes = Changes(
        [FileChange("added", p) for p in ("seen", "next", "covered")],
        {"seen": "a" * 1000, "next": "b" * 1010, "covered": "c" * 900},
    )
    for coverage in ({}, {"covered": changes.fingerprints()["covered"]}):
        sent = changes.render_followup(
            Changes(), "", 1450, coverage=coverage, deprioritize={"seen", "covered"}
        )
        assert "b" * 1010 in sent and "a" * 1000 not in sent


def test_context_delivery_notice_and_partial_page_are_not_saved_as_complete():
    from polyglot_ai.core.ai.models import ToolCall
    from polyglot_ai.core.ai.tool_results import Delivery, OmittedRead, delivery
    from polyglot_ai.core.review.loop_changes import Changes, FileChange
    from polyglot_ai.core.review.loop_reviewer import PatchDelivery

    text = "abcdefghij"
    changes = Changes([FileChange("added", "p")], {"p": text})
    tracker = PatchDelivery(changes, changes, {})
    call = ToolCall("id", "loop_changes", json.dumps({"path": "p"}))
    tracker.tool(call, text, OmittedRead("omitted"))
    assert tracker.snapshot()["p"] == "omitted"
    tracker.tool(call, text, "abc")
    assert tracker.snapshot()["p"].startswith("partial:")
    assert tracker.checkpoint() == ({}, {})
    tracker.tool(call, text, text)
    assert not tracker.missing()
    assert delivery("omitted", "omitted") == Delivery.COMPLETE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "issue"),
    [
        ("", "empty"),
        ("{private", "malformed"),
        ('{"summary":"private"}', "missing"),
        ('{"verdict":"private"}', "invalid"),
        ('{"verdict":"approve","findings":"private"}', "fields"),
        (None, "tool_call"),
    ],
)
async def test_security_verdict_correction_is_specific_and_private(text, issue):
    chunk = (
        _call(1, "file_read", path="private")
        if text is None
        else StreamChunk(delta_content=text, finish_reason="stop")
    )
    provider = _Reviewer([[chunk]])
    ran, record = [], {}
    result = await _review(provider, ran=ran, max_tool_rounds=0, security_record=record)
    assert not ran and result.reply.verdict == "approve"
    assert record["reply_issue"] == issue and record["corrections"] == 1
    assert record["response_finish"] == ("tool_call" if text is None else "stop")
    assert "private" not in json.dumps(record)
    prompt = provider.requests[-1]["messages"][-1]["content"]
    assert "changes_requested" in prompt and "findings" in prompt


@pytest.mark.asyncio
async def test_nested_verdict_in_security_summary_is_not_a_second_answer():
    text = json.dumps(
        {
            "verdict": "approve",
            "summary": 'Example {"verdict":"changes_requested"}',
            "details": {"verdict": "changes_requested"},
        }
    )
    provider = _Reviewer([[StreamChunk(delta_content=text, finish_reason="stop")]])
    record = {}
    result = await _review(provider, security_record=record)
    assert len(provider.requests) == 1 and result.reply.verdict == "approve" and not record


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        '{"verdict":"changes_requested","verdict":"approve"}',
        r'{"verdict":"approve","\u0076erdict":"changes_requested"}',
        '{"verdict":"approve","findings":[{"title":"Issue"}],"findings":[]}',
        '{"verdict":"approve","previous":[{"id":"F1","status":"open","status":"fixed"}]}',
        '{"verdict":"approve","findings":[{"title":"Issue","severity":"high","severity":"low"}]}',
    ],
)
async def test_ordinary_review_rejects_duplicate_keys_even_after_prose(bad):
    provider = _Reviewer(
        [[StreamChunk(delta_content="Review follows.\n" + bad, finish_reason="stop")]] * 2
    )
    result = await _review(provider)
    assert result.reply is None and len(provider.requests) == 2


@pytest.mark.asyncio
async def test_ordinary_duplicate_retry_accepts_valid_final_object_after_prose():
    replies = [
        '{"verdict":"approve","verdict":"approve"}',
        'Example {"id":"F1"}\nFinal review:\n' + BACKED,
    ]
    provider = _Reviewer(
        [[StreamChunk(delta_content=text, finish_reason="stop")] for text in replies]
    )
    result = await _review(provider)
    assert len(provider.requests) == 2
    assert result.reply.findings[0]["title"] == "No limit"


@pytest.mark.asyncio
async def test_reviewer_uses_only_the_replacement_attempt():
    from polyglot_ai.core.review.loop_reviewer import _one_reply

    provider = _Reviewer(
        [
            [
                StreamChunk(delta_content='{"verdict": "reject"}', usage={"prompt_tokens": 35}),
                StreamChunk(restart_reply=True),
                StreamChunk(delta_content=VERDICT, finish_reason="stop"),
            ]
        ]
    )
    text, calls, usage = await _one_reply(provider, "model", "", [], [], 256)
    assert text == VERDICT and not calls and not usage
