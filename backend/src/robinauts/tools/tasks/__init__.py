# SPDX-License-Identifier: Apache-2.0
# Copyright The Robinauts Authors

"""The tasks tool: the agent finishes a task it was given by calling ``task_done``.

A flow's handler gives the task and reads the call back from the transcript; this tool only
checks what the call holds.
"""

from __future__ import annotations

from robinauts.agent_engines.contract.domain import FunctionTool
from robinauts.tools.contract.ports import ToolProvider, TurnScope
from robinauts.tools.tasks.done import done_tool

ID = "tasks"
"""What an agent's ``tools`` names this tool by."""


class TasksTool(ToolProvider):
    __slots__ = ()

    @property
    def id(self) -> str:
        return ID

    def tools_for(self, scope: TurnScope) -> list[FunctionTool]:
        return [done_tool()]


def load() -> ToolProvider:
    return TasksTool()
