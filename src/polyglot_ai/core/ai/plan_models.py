"""Plan data model — structured plans with step-by-step execution tracking."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class PlanStepStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    SKIPPED = "skipped"
    IN_PROGRESS = "in_progress"
    NEEDS_INPUT = "needs_input"
    COMPLETED = "completed"
    FAILED = "failed"


class PlanStatus(str, Enum):
    SKIPPED = "skipped"
    DRAFT = "draft"
    APPROVED = "approved"
    EXECUTING = "executing"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass
class StepInput:
    """One decision owned by the active step, never a tool grant."""

    question: str
    answer: str | None = field(default=None, repr=False)
    delivered: bool = False


@dataclass
class PlanStep:
    index: int
    title: str
    description: str
    files_affected: list[str] = field(default_factory=list)
    status: PlanStepStatus = PlanStepStatus.PENDING
    result: str | None = None
    verification: str | None = None
    verification_mode: str = "exact"
    verification_outputs: list[str] = field(default_factory=list)
    changed_paths: list[str] = field(default_factory=list, init=False, repr=False, compare=False)
    checks: list[dict] = field(default_factory=list, init=False, repr=False, compare=False)
    inputs: list[StepInput] = field(default_factory=list, init=False, repr=False, compare=False)

    def ask(self, question: str) -> None:
        self.inputs.append(StepInput(question))
        self.result = question

    def record_answer(self, answer: str) -> None:
        if not self.inputs or self.inputs[-1].delivered or not answer.strip():
            raise ValueError("No outstanding question or empty plan answer.")
        self.inputs[-1].answer = answer.strip()

    def resume_after_interrupt(self) -> None:
        if self.inputs and not self.inputs[-1].delivered:
            self.inputs[-1].answer = None
            self.status = PlanStepStatus.NEEDS_INPUT
            self.result = self.inputs[-1].question
        else:
            self.status = PlanStepStatus.APPROVED
            self.result = "Interrupted. Check for changes before resuming this step."

    def to_dict(self) -> dict[str, Any]:
        # Answers belong only to this session. A restored checkpoint must
        # ask again rather than run without its decisions.
        questions = "\n".join(item.question for item in self.inputs)
        return {
            "index": self.index,
            "title": self.title,
            "description": self.description,
            "files_affected": self.files_affected,
            "status": PlanStepStatus.NEEDS_INPUT.value if questions else self.status.value,
            "result": questions or self.result,
            "verification": self.verification,
            "verification_mode": self.verification_mode,
            "verification_outputs": self.verification_outputs,
            # Never restore success or store tool logs. Failed checks survive
            # a checkpoint so a fresh executor cannot simply declare success.
            "pending_checks": [c for c in self.checks if not c["passed"]],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PlanStep:
        from polyglot_ai.core.review.execution_checks import restore_pending_exact_scope
        from polyglot_ai.core.review.loop import _valid_check

        step = cls(
            index=data["index"],
            title=data["title"],
            description=data.get("description", ""),
            files_affected=data.get("files_affected", []),
            status=PlanStepStatus(data.get("status", "pending")),
            result=data.get("result"),
            verification=data.get("verification"),
            verification_mode=data.get("verification_mode", "exact"),
            verification_outputs=data.get("verification_outputs", []),
        )
        step.checks = [
            dict(c, passed=False)
            for c in data.get("pending_checks", [])
            if isinstance(c, dict)
            and isinstance(c.get("identity"), str)
            and isinstance(c.get("command"), str)
        ]
        for check in step.checks:
            if "pending_exact_scope" in check and not _valid_check(check):
                # A damaged fingerprint cannot authorize an alternate
                # launch. The original command still needs a rerun.
                check.pop("pending_exact_scope")
            else:
                restore_pending_exact_scope(check)
        if step.status == PlanStepStatus.NEEDS_INPUT:
            step.ask(step.result or "")
        return step


@dataclass
class Plan:
    title: str
    summary: str
    steps: list[PlanStep]
    id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])
    status: PlanStatus = PlanStatus.DRAFT
    created_at: datetime = field(default_factory=datetime.now)
    conversation_id: int | None = None
    original_request: str = ""

    @property
    def progress(self) -> float:
        """0.0 to 1.0 progress based on completed/skipped steps."""
        if not self.steps:
            return 0.0
        done = sum(
            1 for s in self.steps if s.status in (PlanStepStatus.COMPLETED, PlanStepStatus.SKIPPED)
        )
        return done / len(self.steps)

    @property
    def completed_count(self) -> int:
        return sum(1 for s in self.steps if s.status == PlanStepStatus.COMPLETED)

    @property
    def total_count(self) -> int:
        return len(self.steps)

    @property
    def waiting_step(self) -> PlanStep | None:
        return next((s for s in self.steps if s.status == PlanStepStatus.NEEDS_INPUT), None)

    @property
    def all_skipped(self) -> bool:
        return bool(self.steps) and all(s.status == PlanStepStatus.SKIPPED for s in self.steps)

    def interrupt(self, *, invalidate: bool = False) -> None:
        """Pauses can resume. A superseded plan must never be reapproved."""
        if invalidate:
            self.status = PlanStatus.CANCELLED
            for step in self.steps:
                step.inputs.clear()
        elif self.status == PlanStatus.EXECUTING:
            self.status = PlanStatus.PAUSED

    def approve_all(self) -> None:
        """Mark all pending steps as approved."""
        if self.status in (PlanStatus.CANCELLED, PlanStatus.COMPLETED, PlanStatus.SKIPPED):
            return
        if self.waiting_step is not None:
            return
        for s in self.steps:
            if s.status == PlanStepStatus.PENDING:
                s.status = PlanStepStatus.APPROVED
        self.status = PlanStatus.SKIPPED if self.all_skipped else PlanStatus.APPROVED

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "steps": [s.to_dict() for s in self.steps],
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
            "conversation_id": self.conversation_id,
            "original_request": self.original_request,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Plan:
        return cls(
            id=data.get("id", str(uuid.uuid4())[:8]),
            title=data["title"],
            summary=data.get("summary", ""),
            steps=[PlanStep.from_dict(s) for s in data.get("steps", [])],
            status=PlanStatus(data.get("status", "draft")),
            created_at=datetime.fromisoformat(data["created_at"])
            if "created_at" in data
            else datetime.now(),
            conversation_id=data.get("conversation_id"),
            original_request=data.get("original_request", ""),
        )
