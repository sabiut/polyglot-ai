"""A single allowance across model requests, including review and task notes."""

import asyncio
import time
from dataclasses import dataclass, replace
from enum import Enum

from polyglot_ai.core.ai.context_budget import estimate


class TaskLimit(Exception):
    """Reached a safe request boundary. Nothing has been sent."""


class PendingTurn(Enum):
    REQUEST = "initial request"
    RESULTS = "tool results"
    INSTRUCTION = "queued instruction"
    CHECK = "completion check"


@dataclass(frozen=True)
class ExecutionBinding:
    """Capture before the first await. Never rebind a reply to the active project."""

    conversation: object
    root: object
    registry: object
    mode: str

    def matches(self, conversation, root, registry, mode):
        return (
            conversation is self.conversation
            and root == self.root
            and registry is self.registry
            and mode == self.mode
        )


@dataclass(frozen=True)
class ResumePoint:
    """The exact unsent turn. Never infer permission to resume from a role alone."""

    pending: PendingTurn
    tail: object
    length: int
    binding: ExecutionBinding
    checking: bool = False
    tool_work: bool = False

    @classmethod
    def capture(
        cls, pending, messages, binding, previous=None, *, resuming_check=False, tool_work=False
    ):
        if not messages:
            return None
        if pending == PendingTurn.REQUEST:
            checking = resuming_check
        else:
            if previous:
                binding = previous.binding
                tool_work = previous.tool_work
            tool_work = tool_work or pending == PendingTurn.RESULTS
            checking = pending == PendingTurn.CHECK or (
                pending == PendingTurn.RESULTS and bool(previous and previous.checking)
            )
        return cls(pending, messages[-1], len(messages), binding, checking, tool_work)

    def matches(self, messages):
        return bool(messages and len(messages) == self.length and messages[-1] is self.tail)


@dataclass(frozen=True)
class TaskAllowance:
    elapsed: float
    used: int
    attempts: int
    rounds: int
    warned: frozenset[str]


class TaskRun:
    def __init__(self, setting, notify, *, state=None, clock=time.monotonic):
        def limit(key, default, maximum):
            try:
                return max(0, min(int(setting("ai.task_" + key)), maximum))
            except (ValueError, TypeError, OverflowError):
                return default

        self.seconds = limit("minutes", 0, 10080) * 60
        self.tokens = limit("tokens", 0, 10**9)
        self.retries = limit("retries", 1, 5)
        self.notify = notify
        self.clock = clock
        self.state = state
        self.started = self.last_activity = clock()
        self.previous = getattr(state, "active_ms", 0) / 1000
        self.used = getattr(state, "task_input", 0)
        self.attempts = getattr(state, "recoveries", 0)
        self.warned = set()
        self.limit_reached = False
        self.ready = asyncio.Event()
        self.ready.set()
        self.pause_version = 0
        self.paused_at = None
        self.awaiting_approval = False
        self.rounds = 0
        self.role = "Agent"
        self.activity = []
        self.last_attempt = None

    def checkpoint(self, *, renew=False) -> TaskAllowance:
        """Only a limit pause grants fresh time and tokens. Retries stay spent."""
        return TaskAllowance(
            0 if renew else self.elapsed,
            0 if renew else self.used,
            self.attempts,
            self.rounds,
            frozenset() if renew else frozenset(self.warned),
        )

    def restore_allowance(self, saved: TaskAllowance):
        self.previous, self.used, self.attempts = saved.elapsed, saved.used, saved.attempts
        self.rounds = saved.rounds
        self.warned = set(saved.warned)

    def record(self, text):
        self.last_activity = self.clock()
        if not self.activity or self.activity[-1] != text:
            self.activity = [*self.activity[-19:], text]

    @property
    def elapsed(self):
        end = self.clock() if self.paused_at is None else self.paused_at
        return self.previous + end - self.started

    def pause(self, paused):
        if paused:
            self.pause_version += 1
            self.ready.clear()
        else:
            self.ready.set()
        self._update_clock()

    def waiting(self, approval):
        self.awaiting_approval = approval
        self._update_clock()

    def _update_clock(self):
        if self.awaiting_approval or not self.ready.is_set():
            if self.paused_at is None:
                self.paused_at = self.clock()
        elif self.paused_at is not None:
            self.started += self.clock() - self.paused_at
            self.paused_at = None

    def snapshot(self):
        if self.state is not None:
            self.state.active_ms = max(0, int(self.elapsed * 1000))
            self.state.task_input = self.used
            self.state.recoveries = self.attempts

    def check(self):
        for name, used, limit in (
            ("active time", self.elapsed, self.seconds),
            ("input tokens", self.used, self.tokens),
        ):
            if not limit:
                continue
            if used >= limit:
                self.limit_reached = True
                raise TaskLimit(
                    f"Paused — task limit reached for {name}. Resume for a fresh allowance."
                )
            if used >= limit * 0.8 and name not in self.warned:
                self.warned.add(name)
                self.notify(f"At least 80% of the task allowance for {name} has been used.")

    async def before_dispatch(self, guard, *, request=False):
        """Never use a validation that overlapped a pause, even a short pause."""
        while True:
            await self.ready.wait()
            if not self.ready.is_set():
                continue
            version = self.pause_version
            if request:
                self.check()
            result = await guard()
            if self.ready.is_set() and self.pause_version == version:
                if request:
                    self.check()
                return result

    def _begin_attempt(self, phase, metrics):
        """One live report row per actual send, even if the caller never gets a reply."""
        if self.state is None:
            return None
        reviewer = self.role in ("Review", "Audit", "Security")
        if phase is None:
            phase = {
                "Builder": "build",
                "Commit draft": "commit message",
                "Review": f"review {self.state.round + 1}",
                "Security": f"security {self.state.round}",
            }.get(self.role, self.role.lower())
        row = {
            "phase": phase,
            "model": self.state.reviewer_id if reviewer else self.state.builder_id,
            "request": True,
            "in": 0,
            "out": 0,
        }
        if metrics:
            row.update(metrics())
        self.state.usage.append(row)
        self.last_attempt = row
        return row

    async def stream(self, provider, guard, *, refresh=None, phase=None, metrics=None, **params):
        """Retry only an unanswered transient request, never a tool or partial stream."""

        def request_estimate():
            return sum(
                estimate(params.get(k) or "") for k in ("messages", "tools", "system_prompt")
            )

        async def dispatch(guarded_params=None):
            await self.before_dispatch(guard, request=True)
            # Read corrections only after any pause and checkout validation.
            if refresh is not None and (changes := refresh()):
                params.update(changes)
                if guarded_params is not None:
                    guarded_params.update(changes)

        async def recover(guarded_params=None):
            nonlocal charged, started, usage, metadata, row
            if self.attempts >= self.retries:
                return False
            # The stream guard may restart inside this iterator. Usage on
            # the replacement request starts at zero again.
            if started and not charged and self.tokens:
                self.used += request_estimate()
            if row is not None:
                row["phase"] += " interrupted"
            started, charged, usage, metadata = False, 0, {}, {}
            self.snapshot()
            self.check()
            self.notify(
                f"Connection interrupted. Retrying request ({self.attempts + 1}/{self.retries})."
            )
            await asyncio.sleep(min(8, 2**self.attempts))
            await dispatch(guarded_params)
            if guarded_params is not None:
                row = self._begin_attempt(phase, metrics)
            self.attempts += 1
            self.snapshot()
            return True

        if getattr(provider.stream_chat, "task_recovery", False) is True:
            params["_task_recover"] = recover
        await dispatch()
        while True:
            row = self._begin_attempt(phase, metrics)
            usage, metadata = {}, {}
            ended = False
            started = False
            charged = 0
            try:
                async for chunk in provider.stream_chat(**params):
                    if chunk.usage:
                        for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
                            value = chunk.usage.get(key)
                            if type(value) is int and value >= 0:
                                usage[key] = max(usage.get(key, 0), value)
                        amount = usage.get("prompt_tokens", 0)
                        if row is not None:
                            row["in"] = amount
                            row["out"] = usage.get("completion_tokens", 0)
                            if "cached_tokens" in usage and usage["cached_tokens"] <= amount:
                                row["cached"] = usage["cached_tokens"]
                        if amount > charged:
                            self.used += amount - charged
                            charged = amount
                    # The guard can discard a partial attempt. Publish its usage
                    # only with a finished reply so it cannot leak into the next.
                    if "_task_recover" in params:
                        ended = ended or bool(chunk.finish_reason)
                        if chunk.usage:
                            metadata.update(chunk.usage)
                        if ended and metadata and (chunk.finish_reason or chunk.usage):
                            chunk = replace(chunk, usage={**metadata, **usage})
                        elif chunk.usage:
                            chunk = replace(chunk, usage=None)
                    if chunk.finish_reason == "error":
                        if (
                            not started
                            and not charged
                            and self.attempts < self.retries
                            and chunk.error_kind in ("network", "timeout", "overloaded")
                        ):
                            break
                        if (
                            chunk.error_kind in ("network", "timeout", "overloaded")
                            and self.attempts >= self.retries
                        ):
                            self.notify(
                                "Connection interrupted. No automatic retries remain. "
                                "Check the connection and retry when ready."
                            )
                        yield chunk
                        return
                    if (
                        chunk.delta_content
                        or chunk.delta_reasoning
                        or chunk.tool_calls
                        or chunk.finish_reason
                    ):
                        started = True
                        self.last_activity = self.clock()
                    elif getattr(chunk, "activity", None):
                        # Guarded streams hide incomplete tool arguments, but this
                        # attempt has already consumed its input.
                        started = True
                        self.last_activity = self.clock()
                    yield chunk
                else:
                    return
            except (ConnectionError, TimeoutError):
                if started or charged or self.attempts >= self.retries:
                    raise
            finally:
                if started and not charged and self.tokens:
                    self.used += request_estimate()
                    started = False
                self.snapshot()
            await recover()


class ReviewProvider:
    """Supply the same request controls to all of a reviewer's read-only turns."""

    def __init__(self, provider, run, guard):
        self.provider, self.run, self.guard = provider, run, guard

    def __getattr__(self, name):
        return getattr(self.provider, name)

    def stream_chat(self, **kwargs):
        return self.run.stream(self.provider, self.guard, **kwargs)
