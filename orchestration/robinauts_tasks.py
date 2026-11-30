# SPDX-License-Identifier: Apache-2.0
# Copyright The Robinauts Authors

"""neorc's handlers for the flows in ``flows/``: plain functions that reach the Robinauts API.

They run in a neorc worker, which is handed Robinauts' API in ``ROBINAUTS_API_URL``: the
component's address, ``…/robinauts``. The worker ``robinauts start`` starts beside itself
(``docs/architecture/orchestration.md``) is given a service token of ``robinauts/handler`` in
``ROBINAUTS_API_TOKEN``, and the handlers send it as a bearer. Each handler that reaches the
API takes its run's id, ``neorc.flow_run_id``, as ``run``, and names it in
``X-Robinauts-Run``: the server then acts for the person who started that run, and what the
handler opens is that person's. A worker started on its own may be given a person's own token
instead, which acts for that person whatever the run.

They import neither neorc nor Robinauts, and nothing but the standard library, so that the
worker needs nothing installed beside neorc itself.

The guessing game (``flows/guess_number.yaml``) is played between two conversations:

- the **game**, on a Haiku model, which is told the secret number and judges every guess;
- the **guesser**, which is asked to guess, and is told each verdict.

``pick_number`` draws the secret number before either conversation opens. neorc keeps it as
that task's output, so the number exists outside the model.

The handlers carry each answer from one conversation to the other as it is. The one thing
they add is ``"here is the guess: "`` before a guess they hand the game. A turn is waited for
by reading its stream to the end; its answer is then read from the conversation.

The code and review (``flows/code_and_review.yaml``) is two conversations on the agent and
the model the run was started with:

- **implement**: the agent does the task in its session's worktree of the chosen repository,
  which a ``code_task/1`` task payload has the worker start from the chosen branch, pushes the
  session's branch and opens a pull request against the chosen branch;
- **review**: a second conversation reads that pull request in its own worktree, against the
  task, and changes nothing.

The implementing conversation finishes by calling the ``task_done`` tool (the agent names the
``tasks`` tool), and the handler reads that call from the conversation: its status, its
summary, and the pull request's URL and branch in its outputs. A conversation that made no
valid call fails the task, and so does one that says it is blocked, with its reason. The
review ends its answer with one ``RESULT`` line of JSON, which the handler reads for the
verdict; an answer without one, or with one that is not what was asked, fails the task with
what it said.

The worktrees, their branches and the push are the extra worker's, from the same
``[repositories]`` of ``flows.toml`` the form offers (``extra-workers/worker-common/README.md``,
"Repositories and worktrees"); the agent reaches GitHub with the token its worker was given.
The handlers hold none, and name the repository by its id there, which is the folder of its
worktree.

neorc delivers a task at least once: a task that runs again sends its message again. For the
code and review, that is a second pull request.
"""

from __future__ import annotations

import contextvars
import json
import os
import random
import re
import urllib.request
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

API_URL_VARIABLE = "ROBINAUTS_API_URL"
API_TOKEN_VARIABLE = "ROBINAUTS_API_TOKEN"
RUN_HEADER = "X-Robinauts-Run"
"""The header that names the run a handler acts in: the server acts for its starter."""

_RUN: contextvars.ContextVar[str | None] = contextvars.ContextVar("run", default=None)
"""The run of the handler this thread runs, which every request names."""

GAME_PROMPT = (
    "Let's play a guessing game. Your secret number is {number}. Keep it secret: do not write"
    " it until the game is over. Another player will try to guess"
    ' it. Each of my next messages carries their reply, after "here is the guess:". Answer'
    " each one with the verdict alone: HIT if the guess is your number, TOO LOW if it is lower"
    " than your number, TOO HIGH if it is higher. Once they hit it, the game is over. Reply"
    " READY when you are set."
)
"""What opens the game's conversation: the secret number, and how to judge the guesses."""

GUESSING_PROMPT = "guess wich number I'm thinking  between 1 and 10 inclusive"
"""What opens the guesser's conversation, as it was asked for."""

GUESS_PREFIX = "here is the guess: "
"""What a guess is wrapped in before it reaches the game."""

HIT = re.compile(r"\bHIT\b", re.IGNORECASE)
"""How a verdict that ends the game is told apart from TOO LOW and TOO HIGH."""

RESULT = "RESULT"
"""What the line a review's answer ends with starts with, before its JSON."""

TASK_DONE = "task_done"
"""The tool a task's conversation finishes with (``robinauts.tools.tasks``)."""

TASK_DONE_NAMES = frozenset({TASK_DONE, f"mcp__robinauts__{TASK_DONE}"})
"""What a transcript calls it: its own name, or Claude Code's for a tool run in the worker. A
tool server's ``task_done``, ``mcp__<server>__task_done``, is another tool, and does not count."""

PULL_REQUEST = re.compile(r"https://[^/\s]+/[^/\s]+/[^/\s]+/pull/[0-9]+")
"""A pull request's URL, on GitHub or a GitHub Enterprise Server."""

VERDICTS = frozenset({"approve", "request_changes"})
"""What a review may conclude."""

CODE_TASK = "code_task/1"
"""The task payload that has the extra worker make the conversation's worktree of a repository
from a branch (``extra-workers/worker-common/README.md``, "A code task")."""

IMPLEMENT_PROMPT = """\
Work on the repository {repo}, from its branch {base}. Your working directory holds a worktree
of it, the folder `{repo}`, started from {base} on a branch of this conversation's own: work
there, on that branch, and make no other.

The task:

{task}

Do it from start to finish:

1. Do the task in `{repo}`. Run the project's own checks for what you changed, and fix what
   fails.
2. Commit, and push with a plain `git push`, which creates the branch on GitHub with the
   token in your environment.
3. Open a pull request of that branch against {base}, with a title and a description that
   say what changed and why: a POST to `https://api.github.com/repos/<owner>/<name>/pulls`
   with the header `Authorization: Bearer $GITHUB_TOKEN`, where `<owner>/<name>` is the
   repository of `git remote get-url origin`.

Finish by calling the tool `{task_done}`, as the last thing you do, and write nothing after it:

- once the pull request is open: status "done", a summary of what changed, and outputs
  {{"pr_url": "<the pull request's URL>", "branch": "<the branch you pushed>"}};
- if you cannot do the task: status "blocked", and blocked_reason saying why.
"""
"""What opens the implementing conversation. The worktree, its branch and the push are the
extra worker's (``extra-workers/worker-common/README.md``, "Repositories and worktrees")."""

REVIEW_PROMPT = """\
Review the pull request {pr_url}, which was opened to do this task on the repository {repo}:

{task}

Your working directory holds a worktree of {repo}, the folder `{repo}`. Read the pull
request's changes there without checking its branch out: `git fetch origin`, then
`git diff origin/{base}...origin/{branch}`. Judge whether it does the task, whether it is
correct, and whether it is safe to merge. Change nothing, commit nothing, push nothing, and
post nothing.

End your answer with exactly one line, and nothing after it:

{result} {{"verdict": "approve" or "request_changes", "summary": "<two or three sentences>"}}
"""
"""What opens the reviewing conversation."""

TIMEOUT_SECONDS = 30.0
"""Per read: a turn's stream says something at least every few seconds while it runs."""


def api_headers(environ: Mapping[str, str], run: str | None = None) -> dict[str, str]:
    """What every request carries: the API token in ``ROBINAUTS_API_TOKEN`` as a bearer when the
    worker was given one, and the run the handler acts in, when it names one."""
    token = environ.get(API_TOKEN_VARIABLE)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if run is not None:
        headers[RUN_HEADER] = run
    return headers


@contextmanager
def acting_in(run: str | None) -> Iterator[None]:
    """Name ``run`` in every request made inside the block."""
    token = _RUN.set(run)
    try:
        yield
    finally:
        _RUN.reset(token)


def _request(path: str, body: dict[str, Any] | None = None) -> urllib.request.Request:
    url = os.environ[API_URL_VARIABLE].rstrip("/") + path
    headers = api_headers(os.environ, _RUN.get())
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    return urllib.request.Request(url, data=data, headers=headers)


def _get(path: str) -> Any:
    with urllib.request.urlopen(_request(path), timeout=TIMEOUT_SECONDS) as answer:
        return json.load(answer)


def split_repo_branch(value: str) -> tuple[str, str]:
    """A repository's id and its branch, as a form's list of values gives them:
    ``<id>@<branch>``. A branch name holds no ``@``."""
    repo, at, branch = value.rpartition("@")
    if not at or not repo or not branch:
        raise RuntimeError(f"{value!r} is not a repository and a branch, <id>@<branch>")
    return repo, branch


def result_of(answer: str) -> dict[str, Any]:
    """The JSON object of the last line of ``answer`` that starts with ``RESULT``."""
    for line in reversed(answer.splitlines()):
        stripped = line.strip().strip("`").strip()
        if not stripped.startswith(RESULT):
            continue
        try:
            found = json.loads(stripped.removeprefix(RESULT).strip())
        except ValueError:
            break
        if isinstance(found, dict):
            return found
        break
    raise RuntimeError(f"the answer ends with no {RESULT} line of JSON: {answer[-300:]!r}")


def task_outcome(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The arguments of the conversation's last ``task_done`` call whose result is no error;
    ``None`` when it made none. The tool checked them before it answered."""
    parts = [part for message in messages for part in message["parts"]]
    failed = {p["call_id"]: bool(p["is_error"]) for p in parts if p["kind"] == "tool_result"}
    found = None
    for part in parts:
        if part["kind"] != "tool_call" or failed.get(part["call_id"], True):
            continue
        if part["name"] in TASK_DONE_NAMES:
            found = part["arguments"]
    return found


def _first_agent() -> str:
    """The first agent the server offers: the one the workflow talks to, until it names one."""
    agents = _get("/api/agents")["items"]
    if not agents:
        raise RuntimeError("the Robinauts server offers no agent")
    return str(agents[0]["id"])


def model_named(models: list[dict[str, str]], name: str) -> str:
    """The id of the first model whose id or title holds ``name``, in any case."""
    for model in models:
        if name.lower() in model["id"].lower() or name.lower() in model["title"].lower():
            return model["id"]
    offered = ", ".join(m["id"] for m in models) or "none"
    raise RuntimeError(f"the Robinauts server offers no {name} model (it offers: {offered})")


def _run_turn(path: str, body: dict[str, Any]) -> str:
    """Start a turn, wait for its end by reading its stream to the last byte, and return the
    id of its conversation."""
    with urllib.request.urlopen(_request(path, body), timeout=TIMEOUT_SECONDS) as answer:
        conversation = str(answer.headers["X-Robinauts-Conversation-Id"])
        while answer.read(65536):
            pass
    return conversation


def answer_of(opened: dict[str, Any]) -> tuple[str, str]:
    """The id and the text of a conversation's last message, which must be an answer that
    did not fail."""
    messages = opened["messages"]
    last = messages[-1] if messages else None
    if last is None or last["role"] != "assistant" or last.get("failed"):
        ended = opened.get("ended_badly") or {}
        raise RuntimeError(
            f"conversation {opened['conversation']['id']} has no answer to carry: its last turn"
            f" ended {ended.get('state', 'without one')}"
        )
    text = "".join(part["text"] for part in last["parts"] if part["kind"] == "text")
    return str(last["id"]), text


def _latest_answer(conversation: str) -> tuple[str, str]:
    return answer_of(_get(f"/api/conversations/{conversation}"))


def outcome_of(opened: dict[str, Any]) -> dict[str, Any] | None:
    """The ``task_done`` outcome of an opened conversation, whether or not its turn failed
    after the call: the call is the record, and the work it reports is done. Without one, a
    turn that failed says how it ended."""
    outcome = task_outcome(opened["messages"])
    if outcome is None:
        answer_of(opened)
    return outcome


def _say(conversation: str, text: str) -> str:
    """Send ``text`` after the conversation's last answer, wait for the reply, and return it."""
    parent, _ = _latest_answer(conversation)
    _run_turn(f"/api/conversations/{conversation}/turns", {"text": text, "parent_id": parent})
    return _latest_answer(conversation)[1]


def code_task(repo: str, branch: str) -> dict[str, Any]:
    """The task payload of a conversation on ``repo``, its worktree started from ``branch``."""
    return {"task_key": CODE_TASK, "repositories": {repo: {"branch": branch}}}


def _start(
    text: str,
    agent: str,
    *,
    model: str | None = None,
    task_payload: dict[str, Any] | None = None,
) -> str:
    """Start a conversation with ``agent`` and ``text``, wait for its first turn to end, and
    return its id. ``task_payload`` goes beside the text, for the agent's engine."""
    body: dict[str, Any] = {"agent_id": agent, "text": text}
    if task_payload is not None:
        body["task_payload"] = task_payload
    if model is not None:
        body["model_id"] = model
    return _run_turn("/api/turns", body)


def _open(
    text: str,
    *,
    model: str | None = None,
    agent: str | None = None,
    task_payload: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Start a conversation with ``agent``, else the first agent, and ``text``, and wait for its
    first answer. ``task_payload`` goes beside the text, for the agent's engine."""
    agent = agent or _first_agent()
    conversation = _start(text, agent, model=model, task_payload=task_payload)
    return {
        "agent_id": agent,
        "conversation_id": conversation,
        "answer": _latest_answer(conversation)[1],
    }


def pick_number() -> int:
    """The secret number of one game, between 1 and 10 inclusive."""
    return random.randint(1, 10)


def game_prompt(number: int) -> str:
    """What opens the game's conversation, with its secret number."""
    return GAME_PROMPT.format(number=number)


def open_game(model: str, number: int, run: str | None = None) -> dict[str, str]:
    """The game's conversation, on the first model whose id or title holds ``model``: told
    the secret number, and how to judge the guesses."""
    with acting_in(run):
        models = _get("/api/models")["items"]
        return _open(game_prompt(number), model=model_named(models, model))


def open_guesser(run: str | None = None) -> dict[str, str]:
    """The guesser's conversation, asked to guess: its first answer is the first guess."""
    with acting_in(run):
        return _open(GUESSING_PROMPT)


def judge_guess(
    game: dict[str, str], guesser: dict[str, str], run: str | None = None
) -> dict[str, Any]:
    """Carry the guesser's latest answer to the game, after ``GUESS_PREFIX``, and return the
    guess, the game's verdict, and whether it is a hit."""
    with acting_in(run):
        _, guess = _latest_answer(guesser["conversation_id"])
        verdict = _say(game["conversation_id"], GUESS_PREFIX + guess)
    return {"guess": guess, "verdict": verdict, "hit": is_hit(verdict)}


def is_hit(verdict: str) -> bool:
    """Whether the game's verdict ends it."""
    return bool(HIT.search(verdict))


def game_over(judged: list[dict[str, Any]], loop_count: int, max_tries: int) -> bool:
    """The loop's exit condition: the last guess hit, or it was the last try."""
    return bool(judged[-1]["hit"]) or loop_count >= max_tries


def relay_verdict(
    guesser: dict[str, str],
    judged: list[dict[str, Any]],
    over: list[bool],
    run: str | None = None,
) -> str | None:
    """Carry the game's verdict to the guesser as it is, and return its next guess; nothing,
    and send nothing, once the game is over."""
    if over[-1]:
        return None
    with acting_in(run):
        return _say(guesser["conversation_id"], judged[-1]["verdict"])


def summarize(number: int, judged: list[dict[str, Any]]) -> dict[str, Any]:
    """What the run returns: the secret number, whether the guesser won, in how many tries,
    and every round."""
    return {
        "number": number,
        "won": bool(judged[-1]["hit"]),
        "tries": len(judged),
        "rounds": judged,
    }


def implement(
    task: str, repo_branch: str, model: str, agent: str, run: str | None = None
) -> dict[str, Any]:
    """Have ``agent``, on ``model``, do ``task`` in its worktree of the repository and open a
    pull request against the branch; return the pull request, its branch, the agent's summary
    and the conversation."""
    repo, base = split_repo_branch(repo_branch)
    prompt = IMPLEMENT_PROMPT.format(repo=repo, base=base, task=task, task_done=TASK_DONE)
    with acting_in(run):
        conversation = _start(prompt, agent, model=model, task_payload=code_task(repo, base))
        opened = _get(f"/api/conversations/{conversation}")
    done = implementation_of(conversation, outcome_of(opened))
    return {"task": task, "repository": repo, "base": base, **done}


def implementation_of(conversation: str, outcome: dict[str, Any] | None) -> dict[str, Any]:
    """The pull request, its branch and the summary of a finished ``task_done`` call; a
    conversation that made none, or says it is blocked, fails the task with why."""
    if outcome is None:
        raise RuntimeError(
            f"conversation {conversation} ended without calling {TASK_DONE}"
            " (an agent has it when it names the `tasks` tool)"
        )
    if outcome.get("status") == "blocked":
        reason = outcome.get("blocked_reason")
        raise RuntimeError(f"conversation {conversation} is blocked: {reason}")
    outputs = outcome.get("outputs")
    outputs = outputs if isinstance(outputs, dict) else {}
    pr_url = outputs.get("pr_url")
    branch = outputs.get("branch")
    if not isinstance(pr_url, str) or not PULL_REQUEST.fullmatch(pr_url):
        raise RuntimeError(f"conversation {conversation} names no pull request: {outcome!r}")
    if not isinstance(branch, str) or not branch:
        raise RuntimeError(f"conversation {conversation} names no branch: {outcome!r}")
    summary = outcome.get("summary")
    return {
        "pr_url": pr_url,
        "branch": branch,
        "summary": summary if isinstance(summary, str) else "",
        "conversation_id": conversation,
    }


def review(
    implemented: dict[str, Any], model: str, agent: str, run: str | None = None
) -> dict[str, Any]:
    """Have ``agent``, on ``model``, review the pull request ``implement`` opened, against the
    task; return its verdict and summary, with both conversations."""
    prompt = REVIEW_PROMPT.format(
        pr_url=implemented["pr_url"],
        repo=implemented["repository"],
        task=implemented["task"],
        branch=implemented["branch"],
        base=implemented["base"],
        result=RESULT,
    )
    payload = code_task(implemented["repository"], implemented["base"])
    with acting_in(run):
        opened = _open(prompt, model=model, agent=agent, task_payload=payload)
    found = result_of(opened["answer"])
    verdict = found.get("verdict")
    if verdict not in VERDICTS:
        raise RuntimeError(f"conversation {opened['conversation_id']} gives no verdict: {found!r}")
    summary = found.get("summary")
    return {
        "pr_url": implemented["pr_url"],
        "verdict": verdict,
        "summary": summary if isinstance(summary, str) else "",
        "implemented_in": implemented["conversation_id"],
        "reviewed_in": opened["conversation_id"],
    }
