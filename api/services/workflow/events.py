"""Authorize reconnects from admitted identities before opening a workflow event source."""

from collections.abc import Generator, Mapping
from dataclasses import dataclass
from typing import Protocol

from domain.human_input.recipients import HumanInputSurface
from enums.app import AppMode
from enums.creator import CreatorUserRole
from machinery.context import AppRequestContext
from services.entities.passport_entities import WebPassportEndUser
from services.workflow.run_queries import RunReader, WorkflowRunSnapshot

type LiveEvents = Generator[Mapping[str, object] | str]
type WorkflowEvents = Mapping[str, object] | LiveEvents


class RunUnavailableError(LookupError):
    """Missing, inaccessible or unowned run. Only Web distinguishes the denial reason."""


class UnsupportedEventModeError(ValueError):
    """This application cannot stream an active workflow."""


@dataclass(frozen=True, slots=True)
class EventOptions:
    include_state_snapshot: bool
    continue_on_pause: bool


class EventReader(RunReader, Protocol):
    def web_owns_run(self, run: WorkflowRunSnapshot, actor: WebPassportEndUser) -> bool: ...

    def event_creator(self, run: WorkflowRunSnapshot) -> Mapping[str, object]: ...


class EventSource(Protocol):
    def finished(self, run: WorkflowRunSnapshot, creator: Mapping[str, object]) -> Mapping[str, object]: ...

    def subscribe(
        self, run: WorkflowRunSnapshot, mode: AppMode, surface: HumanInputSurface, options: EventOptions
    ) -> LiveEvents: ...


def event_mode(mode: str) -> AppMode:
    """Validate graph mode before an API lookup, or after Web has ruled out a terminal run."""
    app_mode = AppMode.value_of(mode)
    if app_mode not in (AppMode.WORKFLOW, AppMode.ADVANCED_CHAT):
        raise UnsupportedEventModeError()
    return app_mode


@dataclass(frozen=True, slots=True)
class WorkflowEventService:
    reader: EventReader
    source: EventSource

    def web(
        self, scope: AppRequestContext, *, actor: WebPassportEndUser, mode: str, run_id: str, options: EventOptions
    ) -> WorkflowEvents:
        """Allow a persisted Web owner or a valid guest migration. Attribute completion to the original actor."""
        run = self._run(scope, run_id)
        if run.created_by_role != CreatorUserRole.END_USER:
            raise RunUnavailableError(f"WorkflowRun not created by end user, id={run_id}")
        if not self.reader.web_owns_run(run, actor):
            raise RunUnavailableError(f"WorkflowRun not owned by the current end user, id={run_id}")
        if run.finished_at is not None:
            return self.source.finished(run, self.reader.event_creator(run))
        return self.source.subscribe(run, event_mode(mode), HumanInputSurface.WEB_APP, options)

    def owned(
        self,
        scope: AppRequestContext,
        *,
        caller_id: str,
        caller_role: CreatorUserRole,
        mode: AppMode,
        surface: HumanInputSurface,
        run_id: str,
        options: EventOptions,
    ) -> WorkflowEvents:
        """For a mode-checked API caller, hide every other creator before loading outputs or opening a stream."""
        run = self._run(scope, run_id)
        if run.created_by_role != caller_role or run.created_by != caller_id:
            raise RunUnavailableError()
        if run.finished_at is not None:
            return self.source.finished(run, self.reader.event_creator(run))
        return self.source.subscribe(run, mode, surface, options)

    def _run(self, scope: AppRequestContext, run_id: str) -> WorkflowRunSnapshot:
        """Read a detached record within the admitted tenant and app or fail without subscribing."""
        run = self.reader.run(scope, run_id)
        if run is None:
            raise RunUnavailableError(f"WorkflowRun not found, id={run_id}")
        return run
