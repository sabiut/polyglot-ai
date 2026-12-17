"""Tests for ``ToolCallAccumulator`` — streamed tool-call reassembly."""

from polyglot_ai.core.ai.tool_streaming import ToolCallAccumulator


def _chunk(index, *, id=None, name=None, args=None):
    """Build a one-element ``tool_calls`` list like a provider would yield."""
    tc = {"index": index, "function": {}}
    if id is not None:
        tc["id"] = id
    if name is not None:
        tc["function"]["name"] = name
    if args is not None:
        tc["function"]["arguments"] = args
    return [tc]


class TestToolCallAccumulator:
    def test_single_call_assembled_from_fragments(self):
        acc = ToolCallAccumulator()
        acc.add_chunk(_chunk(0, id="call_1", name="file_read"))
        acc.add_chunk(_chunk(0, args='{"path":'))
        acc.add_chunk(_chunk(0, args='"a.py"}'))
        calls = acc.build()
        assert len(calls) == 1
        assert calls[0].id == "call_1"
        assert calls[0].function_name == "file_read"
        assert calls[0].arguments == '{"path":"a.py"}'

    def test_continuation_without_id_appends_to_open_call(self):
        # Later fragments carry no id — they must append to the open call,
        # not be mistaken for a new one.
        acc = ToolCallAccumulator()
        acc.add_chunk(_chunk(0, id="call_1", name="shell_exec", args='{"cmd":'))
        acc.add_chunk(_chunk(0, args='"ls"}'))
        calls = acc.build()
        assert len(calls) == 1
        assert calls[0].arguments == '{"cmd":"ls"}'

    def test_multiple_calls_on_distinct_indices_keep_order(self):
        acc = ToolCallAccumulator()
        acc.add_chunk(_chunk(0, id="a", name="file_read", args="{}"))
        acc.add_chunk(_chunk(1, id="b", name="git_status", args="{}"))
        calls = acc.build()
        assert [c.id for c in calls] == ["a", "b"]
        assert [c.function_name for c in calls] == ["file_read", "git_status"]

    def test_name_less_calls_are_dropped(self):
        acc = ToolCallAccumulator()
        acc.add_chunk(_chunk(0, id="x", args="{}"))  # never gets a name
        assert acc.build() == []

    def test_empty_input_yields_no_calls(self):
        acc = ToolCallAccumulator()
        acc.add_chunk(None)
        acc.add_chunk([])
        assert acc.empty
        assert acc.build() == []

    def test_index_reuse_for_new_id_does_not_corrupt_args(self):
        # The hardening case: a misbehaving provider reuses index 0 for a
        # second, distinct call. The two calls' arguments must not merge.
        acc = ToolCallAccumulator()
        acc.add_chunk(_chunk(0, id="first", name="file_read", args='{"a":1}'))
        acc.add_chunk(_chunk(0, id="second", name="git_status", args='{"b":2}'))
        calls = acc.build()
        assert {c.id for c in calls} == {"first", "second"}
        first = next(c for c in calls if c.id == "first")
        second = next(c for c in calls if c.id == "second")
        assert first.arguments == '{"a":1}'
        assert second.arguments == '{"b":2}'

    def test_summary_is_log_safe(self):
        acc = ToolCallAccumulator()
        acc.add_chunk(_chunk(0, id="a", name="file_read", args="123"))
        s = acc.summary()
        assert s[0] == {"id": "a", "name": "file_read", "args_len": 3}
        # The raw argument string must not appear in the summary.
        assert "123" not in str({k: v for k, v in s[0].items() if k != "args_len"})


class TestAReplyThatFailed:
    """Tool calls from a reply that ended in an error are never built."""

    def _failed(self):
        from polyglot_ai.core.ai.models import FINISH_ERROR, StreamChunk

        return StreamChunk(delta_content="**Rate limited**", finish_reason=FINISH_ERROR)

    def test_a_whole_tool_call_before_the_error_is_dropped(self):
        from polyglot_ai.core.ai.models import StreamChunk

        acc = ToolCallAccumulator()
        acc.take(StreamChunk(tool_calls=_chunk(0, id="a", name="shell_exec", args='{"c":"rm"}')))
        acc.take(self._failed())

        assert acc.failed and acc.empty
        assert acc.build() == []

    def test_half_a_tool_call_before_the_error_is_dropped(self):
        from polyglot_ai.core.ai.models import StreamChunk

        acc = ToolCallAccumulator()
        acc.take(StreamChunk(tool_calls=_chunk(0, id="a", name="file_write", args='{"path": "a')))
        acc.take(self._failed())

        assert acc.build() == []

    def test_nothing_that_arrives_after_the_error_is_kept(self):
        from polyglot_ai.core.ai.models import StreamChunk

        acc = ToolCallAccumulator()
        acc.take(self._failed())
        acc.take(StreamChunk(tool_calls=_chunk(0, id="a", name="file_read", args="{}")))
        acc.add_chunk(_chunk(1, id="b", name="git_status", args="{}"))

        assert acc.build() == []

    def test_a_reply_that_completed_keeps_its_calls(self):
        from polyglot_ai.core.ai.models import StreamChunk

        acc = ToolCallAccumulator()
        acc.take(StreamChunk(tool_calls=_chunk(0, id="a", name="file_read", args="{}")))
        acc.take(StreamChunk(finish_reason="tool_calls"))

        assert not acc.failed
        assert [call.function_name for call in acc.build()] == ["file_read"]

    def test_every_provider_marks_a_failed_reply_the_same_way(self):
        from polyglot_ai.core.ai.claude_oauth import ClaudeOAuthClient
        from polyglot_ai.core.ai.models import FINISH_ERROR
        from polyglot_ai.core.bridge import EventBus

        # The one place every provider's failures are turned into a chunk.
        client = ClaudeOAuthClient(EventBus(), check=False)
        chunk = client._handle_stream_error(RuntimeError("boom"), model="m")

        assert chunk.finish_reason == FINISH_ERROR and chunk.delta_content


class TestAReplyThatDidNotFinish:
    """Tool calls are run only from a reply that ended by asking for them."""

    def _asked(self, ending):
        from polyglot_ai.core.ai.models import StreamChunk

        acc = ToolCallAccumulator()
        acc.take(StreamChunk(tool_calls=_chunk(0, id="a", name="shell_exec", args='{"c":"rm"}')))
        if ending is not None:
            acc.take(StreamChunk(finish_reason=ending))
        return acc

    def test_out_of_output_tokens(self):
        for ending in ("length", "max_tokens"):
            acc = self._asked(ending)

            assert acc.finished_calls() == []
            assert "ran out of output tokens" in acc.unfinished
            assert acc.cut_short and acc.incomplete and not acc.failed

    def test_stopped_by_a_content_filter(self):
        acc = self._asked("content_filter")

        assert acc.finished_calls() == []
        assert "content filter" in acc.unfinished
        assert acc.incomplete

    def test_a_stream_that_just_stopped(self):
        acc = self._asked(None)

        assert acc.finished_calls() == []
        assert "without saying it was complete" in acc.unfinished
        assert acc.incomplete

    def test_an_ending_that_is_not_a_tool_request(self):
        for ending in ("stop", "end_turn", "refusal"):
            acc = self._asked(ending)

            assert acc.finished_calls() == []
            assert ending in acc.unfinished

    def test_either_name_for_a_tool_request_will_do(self):
        for ending in ("tool_calls", "tool_use"):
            acc = self._asked(ending)

            assert [call.function_name for call in acc.finished_calls()] == ["shell_exec"]
            assert acc.unfinished == "" and not acc.incomplete

    def test_a_failed_reply_gives_none_and_needs_no_second_explanation(self):
        from polyglot_ai.core.ai.models import FINISH_ERROR, StreamChunk

        acc = self._asked(None)
        acc.take(StreamChunk(delta_content="**Rate limited**", finish_reason=FINISH_ERROR))

        assert acc.finished_calls() == []
        # The error is already in the reply: nothing more to tell the user.
        assert acc.unfinished == ""
        assert acc.incomplete

    def test_text_alone_is_whole_only_when_the_provider_said_stop(self):
        from polyglot_ai.core.ai.models import StreamChunk

        ended = ToolCallAccumulator()
        ended.take(StreamChunk(delta_content="Hello.", finish_reason="stop"))
        interrupted = ToolCallAccumulator()
        interrupted.take(StreamChunk(delta_content="$ rm -rf bui"))
        cut = ToolCallAccumulator()
        cut.take(StreamChunk(delta_content="$ rm -rf bui", finish_reason="length"))
        paused = ToolCallAccumulator()
        paused.take(StreamChunk(delta_content="Searching", finish_reason="pause_turn"))

        assert ended.whole and not ended.incomplete and ended.stopped_early == ""
        assert interrupted.incomplete
        assert "without saying it was complete" in interrupted.stopped_early
        assert cut.incomplete and cut.cut_short
        assert "ran out of output tokens" in cut.stopped_early
        assert paused.incomplete and "pause_turn" in paused.stopped_early
        # None of these asked for a tool, so there is nothing to say about tools.
        assert not any(acc.unfinished for acc in (ended, interrupted, cut, paused))

    def test_a_failed_text_reply_needs_no_second_explanation(self):
        from polyglot_ai.core.ai.models import FINISH_ERROR, StreamChunk

        acc = ToolCallAccumulator()
        acc.take(StreamChunk(delta_content="Half"))
        acc.take(StreamChunk(delta_content="**Rate limited**", finish_reason=FINISH_ERROR))

        assert acc.incomplete and acc.stopped_early == ""

    def test_every_spelling_of_a_normal_ending_is_stop(self):
        from polyglot_ai.core.ai.models import plain_finish

        for spelling in ("stop", "end_turn", "stop_sequence", "eos", "eos_token"):
            assert plain_finish(spelling) == "stop"
        for other in ("length", "tool_calls", "content_filter", "pause_turn", "error", None):
            assert plain_finish(other) == other
