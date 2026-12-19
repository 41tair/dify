"""Shared scope and filters for Workflow log queries and exports."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from graphon.enums import WorkflowExecutionStatus
from services.entities.log_identity import ConsoleLogIdentity


@dataclass(frozen=True, slots=True)
class WorkflowLogScope:
    """A resolved Workflow app and its owning workspace."""

    tenant_id: str
    app_id: str
    app_name: str | None = None  # Absent when the scope is reconstructed by a CSV writer.


@dataclass(frozen=True, slots=True)
class WorkflowLogExportFilters:
    """Filter published runs by their Logs entries, with time bounds in naive UTC."""

    keyword: str | None = None
    status: WorkflowExecutionStatus | None = None
    created_at_before: datetime | None = None
    created_at_after: datetime | None = None
    end_user_ids: tuple[str, ...] = ()
    account_ids: tuple[str, ...] = ()


class WorkflowLogApp(Protocol):
    """The fields needed from the existing visible Console App reference."""

    @property
    def id(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def mode(self) -> str: ...


@dataclass(frozen=True, slots=True)
class WorkflowAppLogAccount:
    id: str
    name: str
    email: str


@dataclass(frozen=True, slots=True)
class WorkflowAppLogEndUser:
    id: str
    type: str
    is_anonymous: bool
    session_id: str | None


@dataclass(frozen=True, slots=True)
class WorkflowAppLogRunSummary:
    id: str
    version: str | None
    status: str
    triggered_from: str
    error: str | None
    elapsed_time: float | None
    total_tokens: int | None
    total_steps: int | None
    created_at: datetime | None
    finished_at: datetime | None
    exceptions_count: int | None


@dataclass(frozen=True, slots=True)
class WorkflowAppLogItem:
    id: str
    workflow_run: WorkflowAppLogRunSummary | None
    details: dict[str, Any] | None
    created_from: str
    created_by_role: str
    created_by_account: WorkflowAppLogAccount | None
    created_by_end_user: WorkflowAppLogEndUser | None
    created_at: datetime
    evaluation: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class WorkflowAppLogPage:
    page: int
    limit: int
    total: int
    has_more: bool
    data: tuple[WorkflowAppLogItem, ...]


@dataclass(frozen=True, slots=True)
class WorkflowLogExportRow:
    """Detached data for one run, timestamped by its matching log entry."""

    run_id: str
    created_at: datetime
    inputs: str | None
    outputs: str | None
    status: str
    trigger_by: str
    end_user_id: str | None
    account_id: str | None
    account_name: str | None


class WorkflowAppLogQuery(Protocol):
    def count_log_export_rows(self, *, scope: WorkflowLogScope, filters: WorkflowLogExportFilters) -> int | None:
        """Count distinct live runs matching the filters, returning None if the count times out."""
        ...

    def iter_log_export_rows(
        self, *, scope: WorkflowLogScope, filters: WorkflowLogExportFilters
    ) -> Iterable[WorkflowLogExportRow]:
        """Yield the app's matching runs, one per row, releasing the session between batches."""
        ...

    def search_log_identities(self, *, scope: WorkflowLogScope, keyword: str) -> tuple[ConsoleLogIdentity, ...]:
        """Find a bounded set of identities with matching labels or IDs and live logs in the app."""
        ...

    def get_paginated(
        self,
        *,
        tenant_id: str,
        app_id: str,
        keyword: str | None = None,
        status: WorkflowExecutionStatus | None = None,
        created_at_before: datetime | None = None,
        created_at_after: datetime | None = None,
        page: int = 1,
        limit: int = 20,
        detail: bool = False,
        created_by_end_user_session_id: str | None = None,
        created_by_account: str | None = None,
        end_user_ids: tuple[str, ...] = (),
        account_ids: tuple[str, ...] = (),
    ) -> WorkflowAppLogPage: ...
