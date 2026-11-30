# SPDX-License-Identifier: Apache-2.0
# Copyright The Robinauts Authors

"""The platform's own tools over HTTP, in both engines: an agent that names ``sessions`` is
offered ``search_sessions`` like any other tool, and a search from a new conversation finds the
earlier one, of the same person with the same agent alone. An agent that names ``tasks`` is
offered ``task_done``, and the call it finishes with is in the transcript for a flow's handler
to read."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from util import shared_server, stack
from util.controller_db import requires_postgres
from util.fake_openai import CallTool, FakeLocalGPTServer
from util.fake_openai.echo_model import last_question

pytestmark = requires_postgres

RIDDLE = "Why is a raven like a writing-desk?"
NO_IDEA = "No idea"
ASKED_AGAIN = "what's the deal about that raven?"
FOUND = "You asked me that riddle before, and I had no idea."

SEARCHING = """
[agents.langchain_sessions]
title = "LangChain, with its sessions"
system_prompt = "{system_prompt}"
models = ["local_gpt"]
engine = "langchain"
tools = ["sessions"]

[agents.pydantic_ai_sessions]
title = "Pydantic AI, with its sessions"
system_prompt = "{system_prompt}"
models = ["local_gpt"]
engine = "pydantic-ai"
tools = ["sessions"]

[agents.langchain_tasks]
title = "LangChain, finishing tasks"
system_prompt = "{system_prompt}"
models = ["local_gpt"]
engine = "langchain"
tools = ["tasks"]

[agents.pydantic_ai_tasks]
title = "Pydantic AI, finishing tasks"
system_prompt = "{system_prompt}"
models = ["local_gpt"]
engine = "pydantic-ai"
tools = ["tasks"]
"""


class RavenModel:
    """Has no idea about the riddle. Asked about the raven again, it searches the earlier
    sessions for "raven", then answers ``FOUND``. Anything else, it echoes."""

    def reply(self, messages: list[dict[str, Any]]) -> str | CallTool:
        question = last_question(messages)
        if question == RIDDLE:
            return NO_IDEA
        if question == ASKED_AGAIN:
            if messages[-1]["role"] == "tool":
                return FOUND
            return CallTool("search_sessions", {"query": "raven"}, call_id="call_search")
        return question


@shared_server.contributes
@contextmanager
def searching_agents() -> Iterator[shared_server.Contribution]:
    yield shared_server.Contribution(SEARCHING.format(system_prompt=stack.SYSTEM_PROMPT))


@pytest.fixture
def searching(server: stack.Server) -> str:
    """The shared server: its ``<engine>_sessions`` agents are this module's."""
    return server


@pytest.fixture
def raven_api(searching: str, model_server: FakeLocalGPTServer) -> Iterator[httpx.Client]:
    model_server.model = RavenModel()
    model_server.received.clear()
    with stack.client(searching, timeout=30.0) as client:
        yield client


def started(api: httpx.Client, agent: str, text: str) -> str:
    """A new conversation with that agent, its turn finished: its id."""
    response = api.post("/robinauts/api/turns", json={"agent_id": agent, "text": text})
    assert response.status_code == 200, response.text
    data = [line for line in response.text.splitlines() if line.startswith("data: ")]
    ended = json.loads(data[-1].removeprefix("data: "))
    assert (ended["type"], ended.get("outcome")) == ("RUN_FINISHED", None), ended
    return response.headers["x-robinauts-conversation-id"]


def messages_of(api: httpx.Client, cid: str) -> list[dict[str, Any]]:
    opened = api.get(f"/robinauts/api/conversations/{cid}")
    assert opened.status_code == 200, opened.text
    return opened.json()["messages"]


@pytest.mark.parametrize("engine", ["langchain", "pydantic_ai"])
def test_a_new_conversation_searches_the_earlier_one_with_the_same_agent(
    raven_api: httpx.Client, model_server: FakeLocalGPTServer, engine: str
) -> None:
    agent = f"{engine}_sessions"

    # The riddle, asked once of this agent, and once of the same engine's agent without the
    # tool: the search must find the first alone.
    riddle = started(raven_api, agent, RIDDLE)
    [question, answer] = messages_of(raven_api, riddle)
    assert [p["text"] for p in question["parts"]] == [RIDDLE]
    assert [p["text"] for p in answer["parts"]] == [NO_IDEA]
    started(raven_api, engine, RIDDLE)

    # A new conversation: the model is offered the search like any other tool, and calls it.
    model_server.received.clear()
    again = started(raven_api, agent, ASKED_AGAIN)
    offered = [tool["function"] for tool in model_server.received[0]["tools"]]
    [search] = [tool for tool in offered if tool["name"] == "search_sessions"]
    assert search["parameters"]["required"] == ["query"]

    # The call and its result are in the transcript, as any tool's are, before the answer.
    [_, answer] = messages_of(raven_api, again)
    call, result, text = answer["parts"]
    assert (call["kind"], call["name"], call["arguments"]) == (
        "tool_call",
        "search_sessions",
        {"query": "raven"},
    )
    assert (result["kind"], result["call_id"], result["is_error"]) == (
        "tool_result",
        call["call_id"],
        False,
    )
    assert (text["kind"], text["text"]) == ("text", FOUND)

    # What it found: the riddle's conversation alone, quoting the question. Not the one with
    # the other agent, nor the conversation the search was made in.
    found = json.loads(result["text"])
    assert [s["session_id"] for s in found["sessions"]] == [riddle]
    assert [(m["role"], m["excerpt"]) for m in found["sessions"][0]["matches"]] == [
        ("user", RIDDLE)
    ]

    # And the model was handed that same result before it answered.
    [tool_message] = [m for m in model_server.received[-1]["messages"] if m["role"] == "tool"]
    assert json.loads(tool_message["content"]) == found


TASK = "Fix the bug, then say you are done."
FINISHED = {
    "status": "done",
    "summary": "Fixed the bug.",
    "outputs": {"pr_url": "https://github.com/o/r/pull/7", "branch": "rb/7"},
}
HANDLERS = Path(__file__).resolve().parents[3] / "orchestration" / "robinauts_tasks.py"


class FinishingModel:
    """Asked ``TASK``, it calls ``task_done`` without a summary, then again as it should once
    told what was wrong, then answers. Anything else, it echoes."""

    def reply(self, messages: list[dict[str, Any]]) -> str | CallTool:
        question = last_question(messages)
        if question != TASK:
            return question
        results = [m for m in messages if m["role"] == "tool"]
        if not results:
            return CallTool("task_done", {"status": "done"}, call_id="call_wrong")
        if len(results) == 1:
            return CallTool("task_done", FINISHED, call_id="call_done")
        return "Done."


@pytest.fixture
def finishing_api(searching: str, model_server: FakeLocalGPTServer) -> Iterator[httpx.Client]:
    model_server.model = FinishingModel()
    model_server.received.clear()
    with stack.client(searching, timeout=30.0) as client:
        yield client


def handlers() -> ModuleType:
    """The flows' handlers, loaded from their file with no bytecode written."""
    spec = importlib.util.spec_from_file_location("robinauts_tasks", HANDLERS)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    writing = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = writing
    return module


@pytest.mark.parametrize("engine", ["langchain", "pydantic_ai"])
def test_a_task_finishes_with_a_task_done_call_its_handler_reads(
    finishing_api: httpx.Client, model_server: FakeLocalGPTServer, engine: str
) -> None:
    cid = started(finishing_api, f"{engine}_tasks", TASK)

    # The model is offered the tool like any other.
    offered = [tool["function"] for tool in model_server.received[0]["tools"]]
    [done] = [tool for tool in offered if tool["name"] == "task_done"]
    assert done["parameters"]["required"] == ["status", "summary"]

    # The call without a summary is refused in words the model can act on, and the turn goes
    # on; the second call is recorded.
    [_, answer] = messages_of(finishing_api, cid)
    wrong, refused, right, recorded, text = answer["parts"]
    assert (wrong["name"], refused["call_id"], refused["is_error"]) == (
        "task_done",
        wrong["call_id"],
        True,
    )
    assert "`summary` must be a string" in refused["text"]
    assert (right["name"], right["arguments"]) == ("task_done", FINISHED)
    assert (recorded["call_id"], recorded["is_error"]) == (right["call_id"], False)
    assert json.loads(recorded["text"])["recorded"] == FINISHED
    assert (text["kind"], text["text"]) == ("text", "Done.")

    # What the code and review's handler reads from that conversation: the valid call alone.
    tasks = handlers()
    outcome = tasks.task_outcome(messages_of(finishing_api, cid))
    assert outcome == FINISHED
    assert tasks.implementation_of(cid, outcome)["pr_url"] == FINISHED["outputs"]["pr_url"]
