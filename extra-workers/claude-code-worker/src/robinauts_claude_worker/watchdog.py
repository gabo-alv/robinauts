# SPDX-License-Identifier: Apache-2.0
# Copyright The Robinauts Authors

"""One start of Claude Code, as the engine watches it: when it was last heard from, the session
it opened, its process id, and why it failed, if it did.

Kept in the turn's memory alone: the session itself is in the transcripts, so a start that hung
or died is started again on a resume of the session it opened. The engine decides when that is;
this module only records what it saw.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from claude_agent_sdk import CLIConnectionError, ProcessError, SystemMessage


@dataclass(slots=True)
class Watch:
    attempt: int
    """Which start of the turn this is: 1 for the first, then one more for each retry."""
    session: str | None = None
    """The Claude Code session this start opened, once a message has named it."""
    pid: int | None = None
    """Claude Code's process id, for the logs alone; ``None`` when the SDK does not show it."""
    failure: str | None = None
    """Why this start ended without a result, when its process failed or went silent."""
    last_heard: float = field(default_factory=time.monotonic)
    """When Claude Code last wrote something, on the monotonic clock."""

    def heard(self) -> None:
        """Claude Code wrote something, a message on its output or a line on its error."""
        self.last_heard = time.monotonic()

    def saw(self, message: object) -> None:
        self.heard()
        if self.session is None:
            self.session = session_of(message)

    def silent_for(self) -> float:
        return time.monotonic() - self.last_heard


def session_of(message: object) -> str | None:
    """The session a message names: the init message's, or the ``session_id`` of the messages
    that carry one."""
    if isinstance(message, SystemMessage) and message.subtype == "init":
        session = message.data.get("session_id")
    else:
        session = getattr(message, "session_id", None)
    return session if isinstance(session, str) and session else None


def pid_of(client: object) -> int | None:
    """The process id of the Claude Code a connected client started. The SDK keeps it private,
    so it is read if it is there and is ``None`` otherwise."""
    transport = getattr(client, "_transport", None)
    process = getattr(transport, "_process", None)
    pid = getattr(process, "pid", None)
    return pid if isinstance(pid, int) else None


def failure_of(error: ProcessError | CLIConnectionError) -> str:
    """Why Claude Code's process failed, by its exit code or the error's kind: never the
    error's text, which can carry the process's standard error."""
    if isinstance(error, ProcessError) and error.exit_code is not None:
        return f"Claude Code exited with code {error.exit_code}"
    return f"Claude Code's process failed ({type(error).__name__})"
