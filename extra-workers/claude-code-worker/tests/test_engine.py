# SPDX-License-Identifier: Apache-2.0
# Copyright The Robinauts Authors

"""The engine without a Claude Code process: how it opens a session for a checkpoint, what it
refuses before it runs anything, how it starts Claude Code again when it hangs or dies, and what
it forgets."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import replace
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ProcessError,
    ResultError,
    ResultMessage,
    SessionMessage,
    SystemMessage,
    TextBlock,
)

from robinauts.agent_engines.contract.domain import (
    AgentDefinition,
    CheckpointNotFoundError,
    Done,
    EngineError,
    ModelConfig,
    ModelProviderConfig,
    ModelsConfig,
    ProviderKind,
    SessionExistsError,
    SessionNotFoundError,
    TextDelta,
    UnknownModelError,
)
from robinauts.agent_engines.contract.ports import (
    ENTRY_POINTS,
    EngineSettings,
    ProviderKeyLookup,
    StorageConfig,
    StorageKind,
    ToolSecretLookup,
    installed,
)
from robinauts_claude_worker import engine as engine_module
from robinauts_claude_worker.checkpoints import Checkpoint, encode
from robinauts_claude_worker.engine import (
    ENGINE,
    RETRY_NOTICE,
    ClaudeCodeEngine,
    init_claude_code,
)
from robinauts_claude_worker.settings import Settings, SettingsError, settings_from
from robinauts_worker_common.worktrees import Repositories, Repository, WorktreeError

SESSION = str(uuid.uuid4())
A1, A2, U1 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())


class Keys(ProviderKeyLookup):
    def key_for(self, provider_id: str) -> str:
        return "k"


class Secrets(ToolSecretLookup):
    def secret_for(self, server_id: str) -> str:
        return "s"


SETTINGS = EngineSettings(
    models=ModelsConfig(
        providers={
            "anthropic": ModelProviderConfig(
                "anthropic", ProviderKind.ANTHROPIC, "ANTHROPIC_API_KEY"
            ),
            "openai": ModelProviderConfig("openai", ProviderKind.OPENAI, "OPENAI_API_KEY"),
        },
        models={
            "opus": ModelConfig("opus", "anthropic", "claude-opus-5-5"),
            "gpt": ModelConfig("gpt", "openai", "gpt-x"),
        },
    ),
    keys=Keys(),
    tool_secrets=Secrets(),
)
NOTHING = StorageConfig(StorageKind.IN_PROCESS, {})


def container(tmp_path: Path, auth: str = "personal") -> Settings:
    return settings_from(
        {"ROBINAUTS_CLAUDE_AUTH": auth, "ROBINAUTS_CLAUDE_WORKSPACES": str(tmp_path / "workspaces")}
    )


def transcript(*entries: tuple[str, str]) -> list[SessionMessage]:
    return [
        SessionMessage(type=kind, uuid=id_, session_id=SESSION, message={}) for kind, id_ in entries
    ]


def test_the_entry_point_builds_the_engine_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the worker module does: find the engine by its name, call it with the engine
    settings and a storage it does not use, and get an engine on this worker's settings."""
    (found,) = entry_points(group=ENTRY_POINTS, name=ENGINE)
    assert found.load() is init_claude_code
    assert installed()[ENGINE] is init_claude_code
    monkeypatch.setenv("ROBINAUTS_CLAUDE_AUTH", "deployed")
    monkeypatch.setenv("ROBINAUTS_CLAUDE_WORKSPACES", str(tmp_path))
    engine = init_claude_code(SETTINGS, NOTHING)
    assert isinstance(engine, ClaudeCodeEngine)
    assert engine.kinds() == {ProviderKind.ANTHROPIC, ProviderKind.ANTHROPIC_COMPATIBLE}
    assert engine.workspace(uuid.UUID(SESSION)) == tmp_path / SESSION
    monkeypatch.delenv("ROBINAUTS_CLAUDE_AUTH")
    with pytest.raises(SettingsError, match="ROBINAUTS_CLAUDE_AUTH"):
        init_claude_code(SETTINGS, NOTHING)


def test_the_kinds_each_mode_reaches(tmp_path: Path) -> None:
    assert ClaudeCodeEngine(SETTINGS, container(tmp_path)).kinds() == {ProviderKind.ANTHROPIC}
    deployed = ClaudeCodeEngine(SETTINGS, container(tmp_path, "deployed"))
    assert deployed.kinds() == {ProviderKind.ANTHROPIC, ProviderKind.ANTHROPIC_COMPATIBLE}
    assert ENGINE == "claude-code"


def test_a_session_is_a_directory_of_its_own(tmp_path: Path) -> None:
    engine = ClaudeCodeEngine(SETTINGS, container(tmp_path))
    session = uuid.uuid4()
    asyncio.run(engine.setup())
    assert not asyncio.run(engine.exists(session))
    asyncio.run(engine.create(session))
    assert asyncio.run(engine.exists(session))
    assert engine.workspace(session) == tmp_path / "workspaces" / str(session)
    with pytest.raises(SessionExistsError):
        asyncio.run(engine.create(session))
    asyncio.run(engine.forget(session))
    assert not asyncio.run(engine.exists(session))
    asyncio.run(engine.forget(session))


def test_a_first_turn_opens_a_new_session(tmp_path: Path) -> None:
    engine = ClaudeCodeEngine(SETTINGS, container(tmp_path))
    opening = engine.plan(tmp_path, None)
    assert list(opening) == ["session_id"]
    uuid.UUID(opening["session_id"])


def test_the_latest_answer_is_resumed_and_an_earlier_one_forked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = ClaudeCodeEngine(SETTINGS, container(tmp_path))
    asked = []

    def messages(session_id: str, directory: str | None = None, **_: Any) -> list[SessionMessage]:
        asked.append((session_id, directory))
        return transcript(("user", U1), ("assistant", A1), ("user", U1), ("assistant", A2))

    monkeypatch.setattr(engine_module, "get_session_messages", messages)
    latest = engine.plan(tmp_path, encode(Checkpoint(SESSION, A2)))
    assert latest == {"resume": SESSION}
    earlier = engine.plan(tmp_path, encode(Checkpoint(SESSION, A1)))
    assert earlier == {"resume": SESSION, "resume_session_at": A1, "fork_session": True}
    unknown = engine.plan(tmp_path, encode(Checkpoint(SESSION, str(uuid.uuid4()))))
    assert unknown == {"resume": SESSION}
    assert asked == [(SESSION, str(tmp_path))] * 3


def test_a_session_the_transcripts_do_not_hold_is_no_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = ClaudeCodeEngine(SETTINGS, container(tmp_path))
    monkeypatch.setattr(engine_module, "get_session_messages", lambda *a, **k: [])
    with pytest.raises(CheckpointNotFoundError, match="has no transcript"):
        engine.plan(tmp_path, encode(Checkpoint(SESSION, A1)))

    def missing(*a: Any, **k: Any) -> list[SessionMessage]:
        raise FileNotFoundError("no such file")

    monkeypatch.setattr(engine_module, "get_session_messages", missing)
    with pytest.raises(CheckpointNotFoundError, match="no such file"):
        engine.plan(tmp_path, encode(Checkpoint(SESSION, A1)))
    with pytest.raises(CheckpointNotFoundError, match="not one of this engine's"):
        engine.plan(tmp_path, "something-else")


async def first(stream: Any) -> Any:
    async for event in stream:
        return event
    return None


def test_what_a_turn_refuses_before_claude_code_runs(tmp_path: Path) -> None:
    engine = ClaudeCodeEngine(SETTINGS, container(tmp_path))
    session = uuid.uuid4()
    agent = AgentDefinition("be brief")
    turn = dict(model="opus", checkpoint_id=None, timeout_seconds=10.0)
    with pytest.raises(SessionNotFoundError):
        asyncio.run(first(engine.stream(session, agent, "hi", **turn)))
    asyncio.run(engine.create(session))
    with pytest.raises(UnknownModelError):
        asyncio.run(first(engine.stream(session, agent, "hi", **{**turn, "model": "nope"})))
    with pytest.raises(Exception, match="kind this mode cannot reach"):
        asyncio.run(first(engine.stream(session, agent, "hi", **{**turn, "model": "gpt"})))


class Recorded(Repositories):
    """The sessions' worktrees, recorded rather than made; a failure, or a wait, when told."""

    def __init__(self, root: Path, *, fail: bool = False, wait: float = 0.0) -> None:
        hello = Repository("hello", "https://github.com/octo/hello.git", ("main", "dev"))
        super().__init__(root, [hello])
        self.calls: list[tuple[str, str, Path]] = []
        self.asked: list[tuple[dict[str, str] | None, bool]] = []
        self._fail = fail
        self._wait = wait

    async def add_worktrees(
        self,
        session: str,
        folder: Path,
        *,
        starts: Mapping[str, str] | None = None,
        first: bool = True,
    ) -> list[Path]:
        self.calls.append(("add", session, folder))
        self.asked.append((None if starts is None else dict(starts), first))
        await asyncio.sleep(self._wait)
        if self._fail:
            raise WorktreeError("the worktree of hello failed:\nfatal: no")
        return [folder / "hello"]

    async def remove_worktrees(self, session: str, folder: Path) -> None:
        self.calls.append(("remove", session, folder))
        if self._fail:
            raise WorktreeError("removing the worktree of hello failed")


def test_the_worktrees_are_made_before_the_agent_starts(tmp_path: Path) -> None:
    session = uuid.uuid4()
    agent = AgentDefinition("be brief")
    turn = dict(model="opus", checkpoint_id=None, timeout_seconds=10.0)
    # A failure ends the turn, as the engine's error, before Claude Code runs.
    failing = Recorded(tmp_path / "repos", fail=True)
    engine = ClaudeCodeEngine(SETTINGS, container(tmp_path), failing)
    asyncio.run(engine.create(session))
    with pytest.raises(EngineError, match="the worktree of hello failed"):
        asyncio.run(first(engine.stream(session, agent, "hi", **turn)))
    assert failing.calls == [("add", str(session), engine.workspace(session))]
    # The turn's deadline holds them too.
    slow = ClaudeCodeEngine(SETTINGS, container(tmp_path), Recorded(tmp_path, wait=5.0))
    with pytest.raises(TimeoutError):
        asyncio.run(first(slow.stream(session, agent, "hi", **{**turn, "timeout_seconds": 0.1})))
    # A refusal comes first: no worktree for a turn that cannot run.
    failing.calls.clear()
    with pytest.raises(UnknownModelError):
        asyncio.run(first(engine.stream(session, agent, "hi", **{**turn, "model": "nope"})))
    assert failing.calls == []


CODE_TASK = {"task_key": "code_task/1", "repositories": {"hello": {"branch": "dev"}}}


@pytest.mark.parametrize(
    ("payload", "checkpoint", "asked"),
    [
        (None, None, (None, True)),
        ({"task_key": "other/1", "repositories": {"x": {}}}, None, (None, True)),
        (CODE_TASK, None, ({"hello": "dev"}, True)),
        (None, "after-the-first", (None, False)),
    ],
)
def test_a_code_task_decides_the_sessions_worktrees_at_its_first_turn(
    tmp_path: Path,
    payload: dict[str, object] | None,
    checkpoint: str | None,
    asked: tuple[dict[str, str] | None, bool],
) -> None:
    """Its repositories, each from its branch; any other payload, or none, every repository
    from its default branch; a later turn makes none anew. The agent fails to start here, on
    the test's machine: what matters is what was asked of the worktrees before it."""
    session = uuid.uuid4()
    recorded = Recorded(tmp_path / "repos", fail=True)
    engine = ClaudeCodeEngine(SETTINGS, container(tmp_path), recorded)
    asyncio.run(engine.create(session))
    turn = dict(model="opus", checkpoint_id=checkpoint, timeout_seconds=10.0)
    with pytest.raises(EngineError):
        asyncio.run(
            first(engine.stream(session, AgentDefinition(""), "hi", **turn, task_payload=payload))
        )
    assert recorded.asked == [asked]


@pytest.mark.parametrize(
    ("repositories", "said"),
    [
        ({"hello": {"branch": "nope"}}, "hello: branch 'nope' is not one it lists (main, dev)"),
        ({"gone": {"branch": "main"}}, "no repository 'gone' in this worker's flows settings"),
        ({}, "repositories names the ones it works on"),
    ],
)
def test_a_code_task_this_worker_cannot_set_up_ends_the_turn_before_any_worktree(
    tmp_path: Path, repositories: dict[str, object], said: str
) -> None:
    session = uuid.uuid4()
    recorded = Recorded(tmp_path / "repos")
    engine = ClaudeCodeEngine(SETTINGS, container(tmp_path), recorded)
    asyncio.run(engine.create(session))
    payload = {"task_key": "code_task/1", "repositories": repositories}
    turn = dict(model="opus", checkpoint_id=None, timeout_seconds=10.0)
    with pytest.raises(EngineError, match=re.escape(said)):
        asyncio.run(
            first(engine.stream(session, AgentDefinition(""), "hi", **turn, task_payload=payload))
        )
    assert recorded.calls == []
    # A worker without repositories cannot set up any.
    bare = ClaudeCodeEngine(SETTINGS, container(tmp_path))
    asyncio.run(bare.create(session := uuid.uuid4()))
    with pytest.raises(EngineError, match="no repository 'hello'"):
        asyncio.run(
            first(bare.stream(session, AgentDefinition(""), "hi", **turn, task_payload=CODE_TASK))
        )


def test_forgetting_a_session_removes_its_worktrees(tmp_path: Path) -> None:
    session = uuid.uuid4()
    for fail in (False, True):
        recorded = Recorded(tmp_path / "repos", fail=fail)
        engine = ClaudeCodeEngine(SETTINGS, container(tmp_path), recorded)
        asyncio.run(engine.create(session))
        asyncio.run(engine.forget(session))
        assert recorded.calls == [("remove", str(session), engine.workspace(session))]
        assert not engine.workspace(session).exists()


def test_the_repositories_are_cloned_under_the_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROBINAUTS_CLAUDE_AUTH", "deployed")
    monkeypatch.setenv("ROBINAUTS_CLAUDE_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.delenv("ROBINAUTS_FLOWS_DIR", raising=False)
    assert init_claude_code(SETTINGS, NOTHING).repositories is None
    flows = tmp_path / "flows"
    flows.mkdir()
    (flows / "flows.toml").write_text(
        '[repositories.hello]\nurl = "https://github.com/octo/hello"\nbranches = ["main"]\n'
    )
    monkeypatch.setenv("ROBINAUTS_FLOWS_DIR", str(flows))
    repositories = init_claude_code(SETTINGS, NOTHING).repositories
    assert repositories is not None
    assert repositories.root == tmp_path / "workspaces" / "repos"
    assert repositories.repositories == (
        Repository("hello", "https://github.com/octo/hello.git", ("main",)),
    )


def test_the_options_claude_code_is_started_with(tmp_path: Path) -> None:
    deployed = container(tmp_path, "deployed")
    engine = ClaudeCodeEngine(SETTINGS, deployed)
    agent = AgentDefinition("be brief", tools=(), functions=())
    options = engine.options(
        tmp_path, agent, "claude-opus-5-5", {"ANTHROPIC_API_KEY": "k"}, {"session_id": SESSION}
    )
    assert options.cwd == tmp_path
    assert options.model == "claude-opus-5-5"
    assert options.system_prompt == {
        "type": "preset",
        "preset": "claude_code",
        "append": "be brief",
    }
    assert options.permission_mode == "dontAsk"
    assert "Bash" in options.allowed_tools
    assert options.disallowed_tools == ["AskUserQuestion", "ExitPlanMode"]
    assert options.setting_sources == []
    assert options.env == {"ANTHROPIC_API_KEY": "k"}
    assert options.session_id == SESSION
    assert options.include_partial_messages is True
    custom = ClaudeCodeEngine(SETTINGS, replace(deployed, system_prompt="custom"))
    assert custom.options(tmp_path, agent, "m", {}, {}).system_prompt == "be brief"


HANG = "hang"
Play = tuple[list[object], object]
"""What one start of Claude Code does: the messages it sends, then how it ends: ``None`` for
the end of the turn, ``HANG`` for silence, or an error to raise."""


def started(session: str) -> list[object]:
    return [SystemMessage("init", {"session_id": session})]


def answered(session: str) -> list[object]:
    return [
        *started(session),
        AssistantMessage([TextBlock("done")], "m", session_id=session, uuid=A2),
        ResultMessage("success", 1, 1, False, 1, session, result="done"),
    ]


class Starts:
    """The SDK's client, stood in for: each start plays the next of ``plays`` and records the
    options and the prompt it was started with."""

    def __init__(self, *plays: Play) -> None:
        self.plays = list(plays)
        self.asked: list[tuple[ClaudeAgentOptions, str]] = []

    def __call__(self, options: ClaudeAgentOptions) -> Started:
        return Started(self, options, self.plays.pop(0))


class Started:
    def __init__(self, starts: Starts, options: ClaudeAgentOptions, play: Play) -> None:
        self._starts = starts
        self._options = options
        self._play = play

    async def __aenter__(self) -> Started:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def query(self, prompt: str) -> None:
        self._starts.asked.append((self._options, prompt))

    async def receive_response(self) -> Any:
        messages, ending = self._play
        for message in messages:
            yield message
        if ending == HANG:
            await asyncio.Event().wait()
        elif isinstance(ending, BaseException):
            raise ending

    async def interrupt(self) -> None:
        pass


def run_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    starts: Starts,
    checkpoint_id: str | None = None,
) -> list[object]:
    monkeypatch.setattr(engine_module, "ClaudeSDKClient", starts)
    engine = ClaudeCodeEngine(SETTINGS, container(tmp_path))
    session = uuid.uuid4()
    asyncio.run(engine.create(session))

    async def collected() -> list[object]:
        stream = engine.stream(
            session,
            AgentDefinition(""),
            "do it",
            model="opus",
            checkpoint_id=checkpoint_id,
            timeout_seconds=10.0,
        )
        return [event async for event in stream]

    return asyncio.run(collected())


def test_a_silent_claude_code_is_started_again_on_the_session_it_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A first turn: the retry resumes the new session, never opens it twice."""
    monkeypatch.setattr(engine_module, "HANG_SECONDS", 0.05)
    starts = Starts((started(SESSION), HANG), (answered(SESSION), None))
    with caplog.at_level(logging.WARNING):
        events = run_turn(tmp_path, monkeypatch, starts)
    assert events == [TextDelta(RETRY_NOTICE), Done("done", encode(Checkpoint(SESSION, A2)))]
    (first_options, first_prompt), (retry_options, retry_prompt) = starts.asked
    assert first_options.session_id is not None
    assert first_prompt == "do it"
    assert retry_options.resume == SESSION
    assert retry_options.session_id is None
    assert "(no output for 0.05s)" in retry_prompt
    assert retry_prompt.endswith("\n\ndo it")
    assert f"start 1/4 of session {SESSION}" in caplog.text
    assert "do it" not in caplog.text


def test_a_forked_turn_whose_process_failed_resumes_the_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def messages(*_: Any, **__: Any) -> list[SessionMessage]:
        return transcript(("user", U1), ("assistant", A1), ("user", U1), ("assistant", A2))

    monkeypatch.setattr(engine_module, "get_session_messages", messages)
    forked = str(uuid.uuid4())
    starts = Starts(
        (started(forked), ProcessError("Command failed", exit_code=1, stderr="said")),
        (answered(forked), None),
    )
    events = run_turn(tmp_path, monkeypatch, starts, encode(Checkpoint(SESSION, A1)))
    assert events[-1] == Done("done", encode(Checkpoint(forked, A2)))
    (first_options, _), (retry_options, retry_prompt) = starts.asked
    assert first_options.fork_session
    assert first_options.resume == SESSION
    assert retry_options.resume == forked
    assert not retry_options.fork_session
    assert retry_options.resume_session_at is None
    assert "(Claude Code exited with code 1)" in retry_prompt
    assert "said" not in retry_prompt


def test_a_turn_fails_once_its_retries_are_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dead before it named a session, each start opens the turn's new session again."""
    monkeypatch.setattr(engine_module, "RETRIES", 2)
    starts = Starts(*[([], ProcessError("Command failed", exit_code=2))] * 3)
    with pytest.raises(EngineError, match="exited with code 2, after 2 retries"):
        run_turn(tmp_path, monkeypatch, starts)
    assert len(starts.asked) == 3
    assert len({options.session_id for options, _ in starts.asked}) == 1
    assert all(options.resume is None for options, _ in starts.asked)


def test_an_error_result_is_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK's ``ResultError`` is a ``ProcessError``, yet a turn that ended on an error result
    fails as before, on its first start."""
    limited = ResultMessage("error_max_turns", 1, 1, True, 1, SESSION)
    ended = ResultError("max turns", {"subtype": "error_max_turns"}, exit_code=1)
    starts = Starts(([*started(SESSION), limited], ended))
    with pytest.raises(EngineError, match="error_max_turns"):
        run_turn(tmp_path, monkeypatch, starts)
    assert len(starts.asked) == 1
