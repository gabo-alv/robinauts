# SPDX-License-Identifier: Apache-2.0
# Copyright The Robinauts Authors

"""``task_done``: how the agent says a task is finished, or that it cannot finish it.

The call is the record. The tool keeps nothing: its arguments, checked here, stay in the
transcript as the call's, and the handler that gave the task reads them from there. A task
whose agent made no valid call is not finished, whatever its answer says. Whether the work is
right is not this tool's to judge: that is a task of its own, later in the flow.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from robinauts.agent_engines.contract.domain import FunctionTool, FunctionToolError

NAME = "task_done"

DESCRIPTION = (
    "Finish the task you were given. Call it once, as the last thing you do: with status"
    ' "done" when the task is complete, or "blocked" with blocked_reason when you cannot'
    " complete it. Put in outputs what the task asked you to hand back. Nothing you write"
    " after this call is read."
)

DONE = "done"
BLOCKED = "blocked"
STATUSES = (DONE, BLOCKED)

MAX_TEXT = 2000
"""Characters: the longest summary, reason or output value taken."""

MAX_OUTPUTS = 20

MAX_OUTPUT_KEY = 100

INPUT_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": list(STATUSES),
            "description": f'"{DONE}" when the task is complete, "{BLOCKED}" when you cannot'
            " complete it.",
        },
        "summary": {
            "type": "string",
            "description": "What you did and what changed, in a few sentences.",
            "maxLength": MAX_TEXT,
        },
        "outputs": {
            "type": "object",
            "description": "What the task asked you to hand back, by the names it gave.",
            "additionalProperties": {"type": "string", "maxLength": MAX_TEXT},
            "maxProperties": MAX_OUTPUTS,
        },
        "blocked_reason": {
            "type": "string",
            "description": f'Why you cannot complete the task. Only with status "{BLOCKED}".',
            "maxLength": MAX_TEXT,
        },
    },
    "required": ["status", "summary"],
    "additionalProperties": False,
}

RECORDED = "Recorded. End your turn now: nothing you write after this is read."


def done_tool() -> FunctionTool:
    async def call(arguments: Mapping[str, Any]) -> str:
        record = read(arguments)
        return json.dumps({"recorded": record, "next": RECORDED}, ensure_ascii=False)

    return FunctionTool(NAME, DESCRIPTION, INPUT_SCHEMA, call)


def _text(arguments: Mapping[str, Any], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value.strip():
        raise FunctionToolError(f"`{name}` must be a string that says something.")
    if len(value) > MAX_TEXT:
        raise FunctionToolError(f"`{name}` must be at most {MAX_TEXT} characters.")
    return value


def read(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments, checked here: the frameworks hand them over as the model sent them."""
    if unknown := sorted(set(arguments) - set(INPUT_SCHEMA["properties"])):
        raise FunctionToolError(f"Unknown argument(s): {', '.join(unknown)}.")
    status = arguments.get("status")
    if status not in STATUSES:
        raise FunctionToolError(f'`status` must be "{DONE}" or "{BLOCKED}".')
    record: dict[str, Any] = {"status": status, "summary": _text(arguments, "summary")}
    outputs = arguments.get("outputs", {})
    if not isinstance(outputs, Mapping):
        raise FunctionToolError("`outputs` must be an object of strings, by name.")
    if len(outputs) > MAX_OUTPUTS:
        raise FunctionToolError(f"`outputs` must hold at most {MAX_OUTPUTS} values.")
    for key, value in outputs.items():
        if not isinstance(key, str) or not key or len(key) > MAX_OUTPUT_KEY:
            raise FunctionToolError(f"`outputs` names must be 1 to {MAX_OUTPUT_KEY} characters.")
        if not isinstance(value, str) or len(value) > MAX_TEXT:
            raise FunctionToolError(
                f"`outputs.{key}` must be a string of at most {MAX_TEXT} characters."
            )
    record["outputs"] = dict(outputs)
    if status == BLOCKED:
        record["blocked_reason"] = _text(arguments, "blocked_reason")
    elif "blocked_reason" in arguments:
        raise FunctionToolError(f'`blocked_reason` goes with status "{BLOCKED}" alone.')
    return record
