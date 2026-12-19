"""Cross-workspace app reads for the trusted enterprise admin inner API.

CE exposes the Studio-visible app metadata enterprise joins against by app id,
plus what CE itself owns for each app: its published version, access points,
and invocations.
"""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from enums.invocation import MessageStatus, WorkflowRunTriggeredFrom
from graphon.enums import WorkflowExecutionStatus
from libs.pagination_result import PaginatedResult
from services.entities.app_invocation_stats import AppWorkflowRunStats, EnterpriseAppMessageStats
from services.entities.enterprise_app import (
    WORKFLOW_APP_MODES,
    EnterpriseAppDetail,
    EnterpriseAppListEntry,
    EnterpriseAppListItem,
    EnterpriseAppListParams,
    EnterpriseAppRecord,
    EnterpriseAppSummary,
)

INVOCATION_WINDOW = timedelta(hours=24)


class EnterpriseAppStore(Protocol):
    def list_apps(self, params: EnterpriseAppListParams) -> PaginatedResult[EnterpriseAppListEntry]: ...

    def get_app(self, app_id: str) -> EnterpriseAppRecord | None:
        """Return None when the app does not exist or is hidden from Studio."""
        ...


class EnterpriseMessageStatsQuery(Protocol):
    def get_message_stats_by_app_ids(
        self, app_ids: Sequence[str], *, created_since: datetime
    ) -> dict[str, EnterpriseAppMessageStats]:
        """Summarize non-debugger messages per app; apps without messages are absent."""
        ...


class EnterpriseWorkflowStatsQuery(Protocol):
    def get_stats_by_app_ids(
        self,
        tenant_id_by_app_id: Mapping[str, str],
        triggered_from: Sequence[WorkflowRunTriggeredFrom],
        created_since: datetime,
    ) -> dict[str, AppWorkflowRunStats]:
        """Read only the supplied App/workspace pairs and trigger sources.

        Return windowed counts and all-time latest timestamps after the read
        finishes. Apps without qualifying runs are absent.
        """
        ...


# Published workflow runs; debugging and RAG pipeline runs are excluded.
INVOKED_RUN_SOURCES = (
    WorkflowRunTriggeredFrom.APP_RUN,
    WorkflowRunTriggeredFrom.WEBHOOK,
    WorkflowRunTriggeredFrom.SCHEDULE,
    WorkflowRunTriggeredFrom.PLUGIN,
)
# Every finished run that is neither succeeded nor stopped by the user.
FAILED_RUN_STATUSES = frozenset({WorkflowExecutionStatus.FAILED, WorkflowExecutionStatus.PARTIAL_SUCCEEDED})
FAILED_MESSAGE_STATUSES = frozenset({MessageStatus.ERROR})


@dataclass(frozen=True, slots=True)
class _Invocations:
    count: int
    failed_count: int
    last_invoked_at: datetime | None


_NO_INVOCATIONS = _Invocations(count=0, failed_count=0, last_invoked_at=None)


def _invocations[StatusT](
    status_counts: Mapping[StatusT, int], failed: Collection[StatusT], last_created_at: datetime
) -> _Invocations:
    return _Invocations(
        count=sum(status_counts.values()),
        failed_count=sum(count for status, count in status_counts.items() if status in failed),
        last_invoked_at=last_created_at,
    )


class EnterpriseAppService:
    """App queries across tenants, consumed by enterprise dashboard.

    Invocation stats are collected from workflow runs and messages.
    """

    def __init__(
        self,
        *,
        apps: EnterpriseAppStore,
        messages: EnterpriseMessageStatsQuery,
        workflow_runs: EnterpriseWorkflowStatsQuery,
        now: Callable[[], datetime],
    ) -> None:
        """Bind detached cross-workspace reads and the UTC clock. No queries run at construction."""
        self._apps = apps
        self._messages = messages
        self._workflow_runs = workflow_runs
        self._now = now

    def list_apps(self, params: EnterpriseAppListParams) -> PaginatedResult[EnterpriseAppListItem]:
        """Given validated enterprise filters, preserve page order and count only visible Apps' recent calls."""
        page = self._apps.list_apps(params)
        invocations = self._invocations([entry.app for entry in page.items])
        items = [
            EnterpriseAppListItem(
                app=entry.app,
                published=entry.published,
                invocation_count=invocations.get(entry.app.id, _NO_INVOCATIONS).count,
            )
            for entry in page.items
        ]
        return PaginatedResult(items=items, total=page.total, page=page.page, per_page=page.per_page)

    def get_app(self, app_id: str) -> EnterpriseAppDetail | None:
        """Read an admitted App's detail, skipping invocation queries for hidden or absent Apps."""
        record = self._apps.get_app(app_id)
        if record is None:
            return None
        invocations = self._invocations([record.app]).get(record.app.id, _NO_INVOCATIONS)
        return EnterpriseAppDetail(
            app=record.app,
            published_version=record.published_version,
            published_version_count=record.published_version_count,
            site=record.site,
            api=record.api,
            mcp_server=record.mcp_server,
            triggers=record.triggers,
            last_invoked_at=invocations.last_invoked_at,
            invocation_count=invocations.count,
            failed_invocation_count=invocations.failed_count,
        )

    def _invocations(self, apps: Sequence[EnterpriseAppSummary]) -> dict[str, _Invocations]:
        """For the admitted page, read each applicable store once using a shared UTC cutoff."""
        since = self._now() - INVOCATION_WINDOW
        workflow_apps = {app.id: app.workspace_id for app in apps if app.mode in WORKFLOW_APP_MODES}
        message_app_ids = [app.id for app in apps if app.mode not in WORKFLOW_APP_MODES]
        result: dict[str, _Invocations] = {}
        if workflow_apps:
            run_stats = self._workflow_runs.get_stats_by_app_ids(workflow_apps, INVOKED_RUN_SOURCES, since)
            result.update(
                {
                    app_id: _invocations(stats.status_counts, FAILED_RUN_STATUSES, stats.last_created_at)
                    for app_id, stats in run_stats.items()
                }
            )
        if message_app_ids:
            message_stats = self._messages.get_message_stats_by_app_ids(message_app_ids, created_since=since)
            result.update(
                {
                    app_id: _invocations(stats.status_counts, FAILED_MESSAGE_STATUSES, stats.last_created_at)
                    for app_id, stats in message_stats.items()
                }
            )
        return result
