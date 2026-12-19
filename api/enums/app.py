"""App modes shared by persistence and Console admission."""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class AppMode(StrEnum):
    COMPLETION = "completion"
    WORKFLOW = "workflow"
    CHAT = "chat"
    ADVANCED_CHAT = "advanced-chat"
    AGENT_CHAT = "agent-chat"
    # New Agent App type backed by the Dify Agent runtime (distinct from the
    # legacy ``agent-chat`` ReAct app). The app is bound 1:1 to a roster Agent
    # via ``Agent.app_id``; its configuration lives in the Agent Soul snapshot.
    AGENT = "agent"
    CHANNEL = "channel"
    RAG_PIPELINE = "rag-pipeline"

    @classmethod
    def value_of(cls, value: str) -> AppMode:
        """
        Get value of given mode.

        :param value: mode value
        :return: mode
        """
        for mode in cls:
            if mode.value == value:
                return mode
        raise ValueError(f"invalid mode value {value}")


GRAPH_MODES: Final = frozenset({AppMode.WORKFLOW, AppMode.ADVANCED_CHAT})
MESSAGE_MODES: Final = frozenset({AppMode.CHAT, AppMode.AGENT_CHAT, AppMode.COMPLETION})


class WorkflowStopOutcome(StrEnum):
    STOPPED = "stopped"
    NOT_FOUND = "not_found"
    NOT_STOPPABLE = "not_stoppable"
