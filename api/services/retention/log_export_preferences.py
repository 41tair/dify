"""Requester-only mail preferences for all three CSV export kinds."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from services.retention.log_export_task import LogExportKind, LogExportStatus, LogExportTask, LogExportTaskNotFoundError


class LogExportEmailState(StrEnum):
    """The public opt-in state for a task with a live download."""

    OFF = "off"
    WAITING = "waiting"
    QUEUED = "queued"


class LogExportMailUnavailableError(Exception):
    """The deployment cannot send a link to a prepared export."""


class LogExportPreferenceStore(Protocol):
    def get_state(
        self, *, tenant_id: str, app_id: str, task_id: str, export_kind: LogExportKind
    ) -> LogExportEmailState: ...

    def set_enabled(
        self, *, tenant_id: str, app_id: str, task_id: str, export_kind: LogExportKind, requested_by: str, enabled: bool
    ) -> LogExportEmailState: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class LogExportPreferences:
    """Access the private preference only after the caller has been admitted to the task."""

    store: LogExportPreferenceStore
    available: Callable[[], bool]

    def read[T](self, task: LogExportTask[T], account_id: str, kind: LogExportKind) -> LogExportEmailState | None:
        """For a live task, omit unavailable or private state without reading the store."""
        if task.requested_by != account_id or task.status in (LogExportStatus.FAILED, LogExportStatus.CANCELED):
            return None
        if not self.available():
            return None
        return self.store.get_state(
            tenant_id=task.tenant_id, app_id=task.app_id, task_id=task.task_id, export_kind=kind
        )

    def update[T](
        self, task: LogExportTask[T], account_id: str, kind: LogExportKind, *, enabled: bool
    ) -> LogExportEmailState:
        """Hide foreign tasks before checking availability. The store rechecks ownership and queues ready mail."""
        if task.requested_by != account_id:
            raise LogExportTaskNotFoundError
        if not self.available():
            raise LogExportMailUnavailableError
        return self.store.set_enabled(
            tenant_id=task.tenant_id,
            app_id=task.app_id,
            task_id=task.task_id,
            export_kind=kind,
            requested_by=account_id,
            enabled=enabled,
        )
