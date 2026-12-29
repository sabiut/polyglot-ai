"""Parse AI output into structured Plan objects."""

from __future__ import annotations

import json
import logging
import re

from polyglot_ai.core.ai.plan_models import Plan, PlanStep

logger = logging.getLogger(__name__)


class InvalidVerification(ValueError):
    """A draft the model may correct before the user reviews it."""


def valid_output(name):
    return (
        isinstance(name, str)
        and bool(
            re.fullmatch(
                r"(?:(?:reports|test-results)/)?[\w-]+(?:[.-][\w-]+)*\.(?:txt|xml|lcov)", name
            )
        )
        and name.split("/")[-1].lower()
        not in {"requirements.txt", "constraints.txt", "cmakelists.txt", "pom.xml"}
    )


def parse_plan_from_tool_call(arguments: str, original_request: str = "", *, root=None) -> Plan:
    """Parse a create_plan tool call JSON into a Plan object."""
    data = json.loads(arguments)
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list) or not data["steps"]:
        raise ValueError("A plan needs at least one step.")
    if any(not isinstance(data.get(key, ""), str) for key in ("title", "summary")):
        raise ValueError("Plan title and summary must be text.")
    steps = []
    for i, step_data in enumerate(data["steps"]):
        if not isinstance(step_data, dict):
            raise ValueError(f"Invalid step {i + 1}.")
        title = step_data.get("title")
        files = step_data.get("files_affected", [])
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"Step {i + 1} needs a title.")
        if (
            not isinstance(step_data.get("description", ""), str)
            or not isinstance(files, list)
            or not all(isinstance(f, str) for f in files)
        ):
            raise ValueError(f"Invalid description or file list in step {i + 1}.")
        verification = step_data.get("verification") or None
        mode = step_data.get("verification_mode", "equivalent")
        outputs = step_data.get("verification_outputs", [])
        if (
            mode not in ("exact", "equivalent")
            or not isinstance(outputs, list)
            or len(outputs) > 10
            or not all(valid_output(name) for name in outputs)
        ):
            raise InvalidVerification(
                f"Step {i + 1} needs a valid verification mode and literal report paths."
            )
        if not verification:
            mode = "exact"
        if verification is not None:
            from polyglot_ai.core.review.execution_checks import is_check
            from polyglot_ai.core.review.verification_adapters import default_mode

            if not isinstance(verification, str) or not is_check(verification, root=root):
                raise InvalidVerification(
                    f"Step {i + 1} needs a recognized verification command. Use a supported command such as pytest -q. Keep manual instructions in the description."
                )
            if mode == "equivalent":
                mode = default_mode(verification, original_request)
        steps.append(
            PlanStep(
                index=i,
                title=title,
                description=step_data.get("description", ""),
                files_affected=files,
                verification=verification,
                verification_mode=mode,
                verification_outputs=outputs,
            )
        )
    return Plan(
        title=data.get("title", "Implementation Plan"),
        summary=data.get("summary", ""),
        steps=steps,
        original_request=original_request,
    )


def extract_file_paths(text: str) -> list[str]:
    """Extract file paths from text (e.g. src/foo/bar.py)."""
    pattern = r"(?:^|\s|`)((?:[\w.-]+/)+[\w.-]+\.[\w]+)"
    matches = re.findall(pattern, text)
    # Deduplicate while preserving order
    seen: set[str] = set()
    result: list[str] = []
    for m in matches:
        if m not in seen:
            seen.add(m)
            result.append(m)
    return result
