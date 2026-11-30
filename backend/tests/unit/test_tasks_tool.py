# SPDX-License-Identifier: Apache-2.0
# Copyright The Robinauts Authors

"""The tasks tool: what a ``task_done`` call may hold, and what it says back."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

import pytest

from robinauts.agent_engines.contract.domain import FunctionTool, FunctionToolError
from robinauts.shared_domain.domain import Message, Session
from robinauts.tools import tasks
from robinauts.tools.contract.ports import ScopedData, TurnScope
from robinauts.tools.tasks import done
from util.aio import asyncio_test


class NoData(ScopedData):
    """The tool reads nothing of the platform's: any read fails the test."""

    async def sessions(self, limit: int, after: Session | None = None) -> list[Session]:
        raise AssertionError("task_done reads no sessions")

    async def messages(self, session_id: uuid.UUID) -> list[Message]:
        raise AssertionError("task_done reads no messages")


def tool() -> FunctionTool:
    [found] = tasks.load().tools_for(TurnScope(uuid.uuid4(), "coder", NoData()))
    return found


def test_load_gives_the_tool_its_id_and_one_function() -> None:
    assert tasks.load().id == "tasks"
    found = tool()
    assert found.name == "task_done"
    assert found.input_schema["required"] == ["status", "summary"]
    assert found.input_schema["properties"]["status"]["enum"] == ["done", "blocked"]


@pytest.mark.parametrize(
    ("arguments", "record"),
    [
        (
            {"status": "done", "summary": "Fixed it."},
            {"status": "done", "summary": "Fixed it.", "outputs": {}},
        ),
        (
            {
                "status": "done",
                "summary": "Opened the pull request.",
                "outputs": {"pr_url": "https://github.com/o/r/pull/1", "branch": "rb/1"},
            },
            {
                "status": "done",
                "summary": "Opened the pull request.",
                "outputs": {"pr_url": "https://github.com/o/r/pull/1", "branch": "rb/1"},
            },
        ),
        (
            {"status": "blocked", "summary": "Stopped.", "blocked_reason": "No push rights."},
            {
                "status": "blocked",
                "summary": "Stopped.",
                "outputs": {},
                "blocked_reason": "No push rights.",
            },
        ),
    ],
)
@asyncio_test
async def test_a_valid_call_is_recorded_and_the_agent_is_told_to_stop(
    arguments: Mapping[str, Any], record: dict[str, Any]
) -> None:
    said = json.loads(await tool().call(arguments))
    assert said == {"recorded": record, "next": done.RECORDED}


LONG = "x" * (done.MAX_TEXT + 1)


@pytest.mark.parametrize(
    ("arguments", "problem"),
    [
        ({}, '`status` must be "done" or "blocked"'),
        ({"status": "failed", "summary": "s"}, '`status` must be "done" or "blocked"'),
        ({"status": "done"}, "`summary` must be a string"),
        ({"status": "done", "summary": "  "}, "`summary` must be a string"),
        ({"status": "done", "summary": 3}, "`summary` must be a string"),
        ({"status": "done", "summary": LONG}, "`summary` must be at most 2000"),
        ({"status": "done", "summary": "s", "outputs": ["a"]}, "`outputs` must be an object"),
        ({"status": "done", "summary": "s", "outputs": {"n": 1}}, "`outputs.n` must be a string"),
        ({"status": "done", "summary": "s", "outputs": {"n": LONG}}, "`outputs.n` must be"),
        ({"status": "done", "summary": "s", "outputs": {"": "v"}}, "`outputs` names must be"),
        (
            {"status": "done", "summary": "s", "outputs": {f"k{i}": "v" for i in range(21)}},
            "at most 20 values",
        ),
        ({"status": "blocked", "summary": "s"}, "`blocked_reason` must be a string"),
        (
            {"status": "done", "summary": "s", "blocked_reason": "r"},
            '`blocked_reason` goes with status "blocked" alone',
        ),
        ({"status": "done", "summary": "s", "evidence": "e"}, "Unknown argument(s): evidence"),
    ],
)
@asyncio_test
async def test_wrong_arguments_are_refused_in_words_the_model_can_act_on(
    arguments: Mapping[str, Any], problem: str
) -> None:
    with pytest.raises(FunctionToolError, match=re.escape(problem)):
        await tool().call(arguments)
