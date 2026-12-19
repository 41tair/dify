"""Detached data for the Classic Agent message log, including historical tool call formats."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypedDict


@dataclass(frozen=True, slots=True)
class LoggedToolCall:
    name: str
    label: str | Mapping[str, str]
    inputs: Any
    output: Any
    meta: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class LoggedIteration:
    # Older messages may lack token counts, reasoning text or the original tool payload.
    tokens: int | None
    thought: str | None
    inputs: str | None
    observation: str | None
    created_at: datetime
    files: list[Any]
    calls: tuple[LoggedToolCall, ...]


@dataclass(frozen=True, slots=True)
class ClassicAgentLog:
    executor: str | None  # A deleted executor has no display name.
    timezone: str
    created_at: datetime
    elapsed_time: float
    answer_tokens: int
    message_tokens: int
    agent_mode: str | None  # Some saved configurations explicitly set a null strategy.
    config: Mapping[str, object]
    files: Sequence[Mapping[str, object]]
    iterations: tuple[LoggedIteration, ...]


class ClassicLogResult(TypedDict):
    """Keep the historical payload shapes including optional labels, files, and provider-specific metadata."""

    meta: dict[str, Any]
    iterations: list[dict[str, Any]]
    files: Sequence[Mapping[str, object]]
