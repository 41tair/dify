"""Workflow execution values shared by generation, runners and pause/resume."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from threading import Lock
from time import perf_counter
from typing import Any, Self, TypedDict

from pydantic import BaseModel, ConfigDict

from runtime_contracts.generation import UserFrom


class ContainerNodeRunArgs(TypedDict, total=False):
    """Admitted iteration or loop arguments before draft and credential checks.

    Missing or null inputs fail only when execution starts. An absent trace ID
    leaves the run uncorrelated with a caller-provided trace session.
    """

    inputs: Mapping[str, Any] | None
    trace_session_id: str | None


class ContainerNodeRun(BaseModel):
    """The parent execution field selects iteration or loop and keeps its persisted name."""

    model_config = ConfigDict(frozen=True)

    node_id: str
    inputs: Mapping[str, Any]

    @classmethod
    def from_args(cls, node_id: str, args: ContainerNodeRunArgs) -> Self:
        """After admission, check the node before inputs and return a run without starting it.

        Raise ValueError for a missing node or missing/null inputs. Empty inputs are valid.
        """
        if not node_id:
            raise ValueError("node_id is required")
        inputs = args.get("inputs")
        if inputs is None:
            raise ValueError("inputs is required")
        return cls(node_id=node_id, inputs=inputs)


@dataclass(frozen=True)
class WorkflowExecutionIdentity:
    """Resolved caller values crossing execution boundaries without ORM objects."""

    user_id: str
    user_from: UserFrom


@dataclass
class WorkflowExecutionTiming:
    """Settle one execution segment once, excluding time spent paused."""

    elapsed_time: float = 0.0
    _started_at: float | None = field(default=None, init=False, repr=False, compare=False)
    _finished: bool = field(default=False, init=False, repr=False, compare=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    def start(self) -> None:
        """Start timing this segment once. Repeated starts preserve the original timestamp."""
        with self._lock:
            if self._started_at is None:
                self._started_at = perf_counter()

    def finish(self) -> float:
        """Settle a started segment once. Return the accumulated duration unchanged otherwise."""
        with self._lock:
            if self._started_at is not None and not self._finished:
                self.elapsed_time += max(perf_counter() - self._started_at, 0.0)
                self._finished = True
            return self.elapsed_time
